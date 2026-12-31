"""Tests for v1.24.0 direct RP engines (Gemini official REST & OpenAI / magpie)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from wechatbridge import config, main as wb_main, message_flow, postrun, prefs, rp_direct, runner_common, slash_meta, tavern_rp, workspace
from wechatbridge.result import ErrorCategory, RunStatus


def _write_direct_fake_plugin(plugin_dir: Path) -> None:
    """Create a self-contained minimal Tavern-In-AGY dist/core/* fixture for Node CLI tests."""
    dist = plugin_dir / "dist"
    (dist / "core").mkdir(parents=True, exist_ok=True)
    (dist / "agy").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text('{"name":"tavern-in-agy"}', encoding="utf-8")

    (dist / "core/storage.js").write_text(
        r'''
import fs from 'node:fs';
import path from 'node:path';

export class TavernStorage {
  constructor(dir) {
    this.rootDir = dir;
    fs.mkdirSync(dir, { recursive: true });
  }
  file(rel) { return path.join(this.rootDir, rel); }
  read(rel, def) {
    try { return JSON.parse(fs.readFileSync(this.file(rel), 'utf8')); } catch { return def; }
  }
  write(rel, val) {
    const p = this.file(rel);
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, JSON.stringify(val, null, 2));
  }
  getConfig() {
    return this.read('config.json', {
      userName: '旅人',
      userPersona: '好奇的冒险者',
      activeCardId: null,
      activePresetId: null,
      activeLorebookIds: [],
      activeSlots: {},
      imBridge: { outputFormat: { mode: 'clean', includeThinking: false, style: 'prose' } },
    });
  }
  saveConfig(patch) {
    const next = { ...this.getConfig(), ...patch };
    this.write('config.json', next);
    return next;
  }
  getSession(id = 'default') {
    return this.read('sessions/' + id + '.json', {
      id,
      variables: {},
      statData: {},
      state: { location: '王城广场', timeOfDay: '黄昏', mood: '警觉', outfit: '轻甲', affection: 15 },
      turnCount: 0,
      latestOptions: [],
    });
  }
  saveSession(s) { this.write('sessions/' + (s.id || 'default') + '.json', s); return s; }
  getCard(id) { return this.read('cards/' + id + '.json', null); }
  saveCard(c) { this.write('cards/' + c.id + '.json', c); return c; }
  listCards() {
    try { return fs.readdirSync(this.file('cards')).map(f => this.read('cards/' + f, null)).filter(Boolean); }
    catch { return []; }
  }
  getPreset(id) { return this.read('presets/' + id + '.json', null); }
  savePreset(p) { this.write('presets/' + path.basename(String(p.id || 'p')) + '.json', p); return p; }
  getLorebook(id) { return this.read('lorebooks/' + id + '.json', null); }
  saveLorebook(b) { this.write('lorebooks/' + b.id + '.json', b); return b; }
  getGlobalRegexScripts() { return this.read('regex.json', []); }
  setPendingFork() {}
}
''',
        encoding="utf-8",
    )

    (dist / "core/story-log.js").write_text(
        r'''
import fs from 'node:fs';
import path from 'node:path';

export function resolveStoryKey(cardId, slotId = 'default') {
  return slotId === 'default' ? cardId : cardId + '__slot_' + slotId;
}

export function countHistoryMessages(history) {
  let n = 0;
  for (const t of history || []) {
    if (t.userMessage) n += 1;
    if (!t.userOnly) n += 1;
  }
  return n;
}

export function estimateContextTokens(text) {
  return Math.ceil(String(text || '').length / 3);
}

export function storyTurnText(narrative, displayNarrative) {
  let memorySummary = '';
  const cleaned = String(narrative || '').replace(/<memory_summary>([\s\S]*?)<\/memory_summary>/gi, (_m, inner) => {
    memorySummary = inner.trim();
    return '';
  }).trim();
  const display = displayNarrative !== undefined
    ? String(displayNarrative).replace(/<memory_summary>[\s\S]*?<\/memory_summary>/gi, '').trim()
    : undefined;
  return { narrative: cleaned, displayNarrative: display, memorySummary };
}

export class StoryLogStore {
  constructor(dir) {
    this.dir = path.join(dir, 'stories');
    fs.mkdirSync(this.dir, { recursive: true });
  }
  p(k) { return path.join(this.dir, String(k).replace(/[^a-zA-Z0-9_\-\u4e00-\u9fa5]/g, '_') + '.jsonl'); }
  readTurns(k) {
    try { return fs.readFileSync(this.p(k), 'utf8').split('\n').filter(Boolean).map(l => JSON.parse(l)); }
    catch { return []; }
  }
  appendTurn(k, turnData) {
    const existing = this.readTurns(k);
    const turn = { index: existing.length + 1, ...turnData };
    fs.appendFileSync(this.p(k), JSON.stringify(turn) + '\n', 'utf8');
    return turn;
  }
}
''',
        encoding="utf-8",
    )

    (dist / "core/types.js").write_text(
        "export function createDefaultState() { return { location: '', timeOfDay: '', mood: '', outfit: '', affection: 0 }; }\n",
        encoding="utf-8",
    )

    (dist / "core/story-input.js").write_text(
        r'''
export function buildStoryInput(turns, rawUserInput, cfg, card, storyKey) {
  const history = Array.isArray(turns) ? turns : [];
  let userInput = String(rawUserInput || '');
  const trimmed = userInput.trim();
  if (/^[1-9]\d*$/.test(trimmed)) {
    const idx = Number(trimmed) - 1;
    const latest = history.at(-1)?.options || [];
    if (latest[idx]) {
      const optText = latest[idx].text || latest[idx].label || '';
      userInput = `${trimmed}\n【已选行动】${optText}`;
    }
  }
  const scanMessages = [...history.map(t => t.narrative || ''), userInput].filter(Boolean);
  return { userInput, history, scanMessages };
}
''',
        encoding="utf-8",
    )

    (dist / "core/lorebook-engine.js").write_text(
        r'''
export function scanLorebooks(books) {
  const constantBefore = [];
  const constantAfter = [];
  const triggered = [];
  for (const b of books || []) {
    for (const entry of b.entries || []) {
      if (entry.enabled === false) continue;
      const item = { entry };
      if (entry.position === 'before_char') constantBefore.push(item);
      else if (entry.position === 'after_char') constantAfter.push(item);
      else triggered.push(item);
    }
  }
  return { constantBefore, constantAfter, triggered };
}
''',
        encoding="utf-8",
    )

    (dist / "core/regex-engine.js").write_text(
        r'''
export function resolveRegexScripts(globalScripts, preset, card) {
  return [...(globalScripts || []), ...(preset?.regexScripts || []), ...(card?.regexScripts || [])];
}
export function applyRegexScripts(text, scripts) {
  let out = String(text || '');
  for (const s of scripts || []) {
    if (!s || s.disabled || !s.findRegex) continue;
    try {
      const m = String(s.findRegex).match(/^\/([\s\S]+)\/([gimsuy]*)$/);
      const re = m ? new RegExp(m[1], m[2] || 'g') : new RegExp(String(s.findRegex), 'g');
      out = out.replace(re, String(s.replaceString ?? ''));
    } catch {}
  }
  return out;
}
export function stripInitVarBlocks(text) { return String(text || '').replace(/\[initvar\][\s\S]*?\[\/initvar\]/gi, ''); }
export function stripPromptOptionBlocks(text) { return String(text || '').replace(/<options>[\s\S]*?<\/options>/gi, ''); }
export function closeDanglingCotTags(text) {
  const s = String(text || '');
  if (/<thinking>/i.test(s) && !/<\/thinking>/i.test(s)) return s + '</thinking>';
  return s;
}
''',
        encoding="utf-8",
    )

    (dist / "core/ejs-engine.js").write_text(
        r'''
export function hasEjsInAssets() { return false; }
export function hasEjsTemplate() { return false; }
export async function initEjsSandbox() {}
export function renderEjsTemplate(raw) { return String(raw || ''); }
''',
        encoding="utf-8",
    )

    (dist / "core/macro-engine.js").write_text(
        r'''
export function evaluateMacros(text, ctx) {
  return String(text || '')
    .replace(/\{\{char\}\}/g, ctx?.char || '')
    .replace(/\{\{user\}\}/g, ctx?.user || '');
}
''',
        encoding="utf-8",
    )

    (dist / "core/mvu-engine.js").write_text(
        r'''
export function extractInitVarFromLorebooks() { return { 好感度: 10, 金币: 50 }; }
export function extractInitVarFromText() { return null; }
export function mergeInitVarDefaults(a, b) { return { ...a, ...b }; }
export function computeMvuBlockSignature(text) { return 'sig:' + String(text || '').length; }
export function applyMvuUpdates(statData, text, opts = {}) {
  const next = { ...(statData || {}) };
  let appliedCount = 0;
  const cleanedText = String(text || '').replace(/<UpdateVariable>([\s\S]*?)<\/UpdateVariable>/gi, (_m, body) => {
    const matches = body.matchAll(/_\.assign\(\s*['"]([^'"]+)['"]\s*,\s*([^)]+)\)/g);
    for (const m of matches) {
      const key = m[1];
      const rawVal = m[2].trim();
      const val = /^-?\d+(\.\d+)?$/.test(rawVal) ? Number(rawVal) : rawVal.replace(/^['"]|['"]$/g, '');
      next[key] = val;
      appliedCount += 1;
      if (typeof opts.onCommand === 'function') opts.onCommand(`_.assign('${key}', ${rawVal})`);
    }
    return '';
  }).trim();
  return { statData: next, cleanedText, appliedCount };
}
export function splitMvuNarrative(text) {
  return { cleanedText: String(text || '').trim(), displayText: undefined };
}
''',
        encoding="utf-8",
    )

    (dist / "core/memory-engine.js").write_text(
        r'''
export function stripMemorySummaryTags(text) {
  return String(text || '').replace(/<memory_summary>[\s\S]*?<\/memory_summary>/gi, '');
}
export function resolveMemoryPluginConfig(cfg) {
  return { enabled: Boolean(cfg?.enabled), recentFullFloors: cfg?.recentFullFloors || 4, summaryLengthHint: 160 };
}
export function splitTurnsByRecentFloors(history, recentFullFloors) {
  const cut = Math.max(0, history.length - recentFullFloors);
  return {
    summarizedTurns: history.slice(0, cut),
    fullEntries: history.slice(cut).map(turn => ({ turn, includeUserFull: true })),
  };
}
export function extractMemorySummary(text) {
  const m = String(text || '').match(/<memory_summary>([\s\S]*?)<\/memory_summary>/i);
  return { summary: m ? m[1].trim() : '' };
}
export function buildFallbackSummary(turn) { return String(turn.narrative || '').slice(0, 60); }
export function buildMemoryPromptInstruction(cfg) {
  return cfg?.enabled ? '请在 story_commit_turn 的 narrative 参数正文末尾附带 <memory_summary> 摘要。' : '';
}
''',
        encoding="utf-8",
    )

    (dist / "core/bopomofo-filter.js").write_text(
        r'''
export function filterSensitiveWordsToBopomofo(text) { return { text, hitCount: 0 }; }
export function buildBopomofoFilterHint() { return ''; }
''',
        encoding="utf-8",
    )

    (dist / "core/preset-parser.js").write_text(
        r'''
export function compareInChatDepthBlocks(a, b) {
  if (a.depth !== b.depth) return b.depth - a.depth;
  if (a.order !== b.order) return a.order - b.order;
  return a.seq - b.seq;
}
export function parsePresetJson(raw, opts = {}) {
  const name = String(opts.name || raw.name || 'preset');
  const id = raw.id !== undefined ? String(raw.id) : name.toLowerCase().replace(/[^a-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '') || 'preset-imported';
  const prompts = Array.isArray(raw.prompts) ? raw.prompts.map((p, idx) => ({
    identifier: p.identifier || `p-${idx}`,
    role: p.role || 'system',
    enabled: p.enabled !== false,
    marker: Boolean(p.marker),
    content: typeof p.content === 'string' ? p.content : '',
    injectionPosition: p.injection_position ?? p.injectionPosition ?? 0,
    injectionDepth: p.injection_depth ?? p.injectionDepth ?? 0,
    injectionOrder: p.injection_order ?? p.injectionOrder ?? 100,
  })) : [];
  const regexScripts = Array.isArray(raw.extensions?.regex_scripts) ? raw.extensions.regex_scripts : [];
  return {
    id,
    name,
    prompts,
    regexScripts,
    samplingMeta: {
      temperature: raw.temperature ?? 0.8,
      top_p: raw.top_p ?? 0.95,
      top_k: raw.top_k ?? 40,
      openai_max_tokens: raw.openai_max_tokens ?? 2048,
    },
  };
}
''',
        encoding="utf-8",
    )

    (dist / "core/regex-parser.js").write_text(
        "export function isRegexImportJson() { return false; }\nexport function parseRegexImportJson() { return []; }\n",
        encoding="utf-8",
    )

    (dist / "core/card-parser.js").write_text(
        "export function parseCharacterCardPng() { throw new Error('unused'); }\nexport function parseCharacterCardJson() { throw new Error('unused'); }\n",
        encoding="utf-8",
    )

    (dist / "core/prompt-assembler.js").write_text(
        r'''
export function formatCompactState(state, charName) {
  return `[State:${charName}] 地点=${state.location || '未知'} 好感=${state.affection ?? 0}`;
}
''',
        encoding="utf-8",
    )

    (dist / "core/im-formatter.js").write_text(
        r'''
export function stripHtmlWidgetsFromText(s) { return String(s || '').replace(/<script>[\s\S]*?<\/script>/g, '').trim(); }
export function stripCustomXmlTags(s) {
  return String(s || '')
    .replace(/<options>[\s\S]*?<\/options>/gi, '')
    .replace(/<UpdateVariable>[\s\S]*?<\/UpdateVariable>/gi, '')
    .replace(/<memory_summary>[\s\S]*?<\/memory_summary>/gi, '')
    .replace(/<story_start>/gi, '')
    .trim();
}
export function extractThinkingBlocks(s) {
  const thinking = [];
  const stripped = String(s || '').replace(/<(thinking|thought)>([\s\S]*?)<\/\1>/gi, (_m, _t, inner) => {
    thinking.push(inner.trim());
    return '';
  }).trim();
  return { thinking, stripped };
}
export function extractTurnOptions({ narrative, displayNarrative }) {
  const src = String(displayNarrative || narrative || '');
  const m = src.match(/<options>([\s\S]*?)<\/options>/i);
  if (!m) return [];
  return m[1].split('\n').map(l => l.trim()).filter(Boolean).map((line, i) => {
    const clean = line.replace(/^\d+[.)、]\s*/, '');
    return { label: `选项 ${i + 1}`, category: `选项 ${i + 1}`, text: clean };
  });
}
export function formatImTurnOutput({ turn, charName }) {
  const clean = stripCustomXmlTags(turn.displayNarrative ?? turn.narrative);
  return { text: `✦ ${charName} · 第 #${turn.index} 楼\n\n${clean}` };
}
''',
        encoding="utf-8",
    )

    (dist / "core/writer-lease.js").write_text("export function clearAllLeases() {}\n", encoding="utf-8")
    (dist / "core/story-turn-handoff.js").write_text(
        "export function clearTurnHandoff() {} export function clearPlotHandoff() {}\n",
        encoding="utf-8",
    )


class DirectRpFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.session = self.root / "session"
        self.session.mkdir()
        self.data = self.root / "data"
        self.plugin = self.root / "plugin"
        _write_direct_fake_plugin(self.plugin)

        clean_env = {
            "WECHATBRIDGE_TAVERN_PLUGIN_ROOT": str(self.plugin),
            "WECHATBRIDGE_TAVERN_DATA_DIR": str(self.data),
            "WECHATBRIDGE_RP_PROVIDER": "",
            "WECHATBRIDGE_RP_THINKING": "",
            "WECHATBRIDGE_RP_GEMINI_BASE_URL": "",
            "WECHATBRIDGE_RP_GEMINI_API_KEY": "",
            "WECHATBRIDGE_RP_GEMINI_MODEL": "",
            "GEMINI_API_KEY": "",
            "WECHATBRIDGE_RP_OPENAI_BASE_URL": "",
            "WECHATBRIDGE_RP_OPENAI_API_KEY": "",
            "WECHATBRIDGE_RP_OPENAI_MODEL": "",
        }
        self.env = mock.patch.dict(os.environ, clean_env)
        self.env.start()
        self.addCleanup(self.env.stop)

        self.cfg = mock.patch.object(config, "instance_path", lambda kind: str(self.root / kind))
        self.cfg.start()
        self.addCleanup(self.cfg.stop)
        self.sdir = mock.patch.object(runner_common, "get_session_dir", return_value=str(self.session))
        self.sdir.start()
        self.addCleanup(self.sdir.stop)
        self.cfg_session = mock.patch.object(config.config, "session_base_dir", str(self.root / "sessions"))
        self.cfg_session.start()
        self.addCleanup(self.cfg_session.stop)
        self.orig_session = mock.patch.object(workspace, "_ORIG_GET_SESSION_DIR", return_value=str(self.session))
        self.orig_session.start()
        self.addCleanup(self.orig_session.stop)
        self.trp_sdir = mock.patch.object(tavern_rp, "get_session_dir", return_value=str(self.session))
        self.trp_sdir.start()
        self.addCleanup(self.trp_sdir.stop)
        self.sm_sdir = mock.patch.object(slash_meta, "_resolve_session_dir", return_value=str(self.session))
        self.sm_sdir.start()
        self.addCleanup(self.sm_sdir.stop)

        prefs.save_prefs(prefs.default_prefs())
        self.addCleanup(postrun.clear_post_run_hooks)

    def _seed_card_and_preset(self):
        (self.data / "cards").mkdir(parents=True, exist_ok=True)
        (self.data / "presets").mkdir(parents=True, exist_ok=True)
        (self.data / "lorebooks").mkdir(parents=True, exist_ok=True)

        card = {
            "id": "knight-card",
            "name": "艾琳娜",
            "description": "王国女骑士，{{char}} 与 {{user}} 并肩作战。",
            "personality": "正直而克制",
            "scenario": "王城暗流涌动",
            "firstMessage": "暮色降临，艾琳娜收起长剑望向你。",
            "alternateGreetings": [],
        }
        preset = {
            "id": "preset-1",
            "name": "测试预设",
            "samplingMeta": {
                "temperature": 0.85,
                "top_p": 0.92,
                "top_k": 40,
                "openai_max_tokens": 4096,
                "presence_penalty": 0.2,
                "frequency_penalty": 0.1,
            },
            "prompts": [
                {"identifier": "sys-head", "role": "system", "enabled": True, "content": "主系统指令：扮演 {{char}}"},
                {"identifier": "disabled-blk", "role": "system", "enabled": False, "content": "SHOULD_NOT_APPEAR"},
                {"identifier": "worldInfoBefore", "marker": True, "role": "system", "enabled": True},
                {"identifier": "charDescription", "marker": True, "role": "system", "enabled": True},
                {"identifier": "chatHistory", "marker": True, "role": "system", "enabled": True},
                {
                    "identifier": "depth-1-note",
                    "role": "system",
                    "enabled": True,
                    "injectionPosition": 1,
                    "injectionDepth": 1,
                    "injectionOrder": 10,
                    "content": "DEPTH_1_REMINDER",
                },
                {
                    "identifier": "depth-0-note",
                    "role": "system",
                    "enabled": True,
                    "injectionPosition": 1,
                    "injectionDepth": 0,
                    "injectionOrder": 20,
                    "content": "DEPTH_0_REMINDER",
                },
                {"identifier": "post-sys", "role": "system", "enabled": True, "content": "POST_HISTORY_RULE"},
                {"identifier": "prefill", "role": "assistant", "enabled": True, "content": "<story_start>"},
            ],
        }
        lore = {
            "id": "lore-1",
            "name": "世界书",
            "entries": [
                {"id": "e1", "enabled": True, "position": "before_char", "order": 1, "content": "LORE_BEFORE_CHAR"},
                {"id": "e2", "enabled": True, "position": "in_chat", "role": "system", "depth": 0, "order": 5, "content": "LORE_IN_CHAT_D0"},
            ],
        }
        cfg = {
            "enabled": True,
            "userName": "旅人",
            "userPersona": "王城访客",
            "activeCardId": "knight-card",
            "activePresetId": "preset-1",
            "activeLorebookIds": ["lore-1"],
            "activeSlots": {"knight-card": "default"},
            "imBridge": {"outputFormat": {"mode": "clean", "includeThinking": False, "style": "prose"}},
        }
        (self.data / "cards/knight-card.json").write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
        (self.data / "presets/preset-1.json").write_text(json.dumps(preset, ensure_ascii=False), encoding="utf-8")
        (self.data / "lorebooks/lore-1.json").write_text(json.dumps(lore, ensure_ascii=False), encoding="utf-8")
        (self.data / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


class TestNodeDirectProtocol(DirectRpFixture):
    async def test_assemble_no_active_card(self):
        reply = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "你好"},
        )
        self.assertFalse(reply.get("ok"))
        self.assertEqual(reply.get("code"), "NO_ACTIVE_CARD")

    async def test_assemble_preset_order_depth_prefill_layout_and_numeric_option(self):
        self._seed_card_and_preset()
        # Seed a prior turn with 3 options so numeric choice "2" expands cleanly.
        (self.data / "stories").mkdir(parents=True, exist_ok=True)
        prior_turn = {
            "index": 1,
            "userMessage": "初遇",
            "userName": "旅人",
            "narrative": "艾琳娜递出一封密封信件。",
            "options": [
                {"label": "选项 1", "category": "选项 1", "text": "当场拆开信封"},
                {"label": "选项 2", "category": "选项 2", "text": "追问昨夜信件的来历"},
                {"label": "选项 3", "category": "选项 3", "text": "收下信件告辞"},
            ],
        }
        (self.data / "stories/knight-card.jsonl").write_text(
            json.dumps(prior_turn, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        reply = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "2"},
        )
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(reply.get("storyKey"), "knight-card")
        self.assertEqual(reply.get("cardName"), "艾琳娜")
        self.assertEqual(reply.get("resolvedUserInput"), "2\n【已选行动】追问昨夜信件的来历")
        self.assertNotIn("微信移动端排版", reply.get("resolvedUserInput", ""))

        msgs = reply["messages"]
        contents = [m["content"] for m in msgs]
        self.assertTrue(any("主系统指令：扮演 艾琳娜" in c for c in contents))
        self.assertFalse(any("SHOULD_NOT_APPEAR" in c for c in contents))
        self.assertTrue(any("LORE_BEFORE_CHAR" in c for c in contents))

        # Check @D depth insertion: DEPTH_1_REMINDER before user input, LORE_IN_CHAT_D0 & DEPTH_0_REMINDER after user input
        idx_user = next(i for i, m in enumerate(msgs) if m["role"] == "user" and "追问昨夜信件的来历" in m["content"])
        idx_d1 = next(i for i, m in enumerate(msgs) if "DEPTH_1_REMINDER" in m["content"])
        idx_lore_d0 = next(i for i, m in enumerate(msgs) if "LORE_IN_CHAT_D0" in m["content"])
        idx_d0 = next(i for i, m in enumerate(msgs) if "DEPTH_0_REMINDER" in m["content"])
        self.assertLess(idx_d1, idx_user)
        self.assertGreater(idx_lore_d0, idx_user)
        self.assertGreater(idx_d0, idx_lore_d0)

        # Layout guide is an independent system message BEFORE trailing assistant prefill
        idx_layout = next(i for i, m in enumerate(msgs) if m["role"] == "system" and "微信" in m["content"] and "排版" in m["content"])
        self.assertEqual(msgs[-1]["role"], "assistant")
        self.assertEqual(msgs[-1]["content"], "<story_start>")
        self.assertEqual(reply.get("prefillText"), "<story_start>")
        self.assertLess(idx_layout, len(msgs) - 1)

        # Sampling params extracted
        self.assertEqual(reply["sampling"]["temperature"], 0.85)
        self.assertEqual(reply["sampling"]["topP"], 0.92)
        self.assertEqual(reply["sampling"]["topK"], 40)
        self.assertEqual(reply["sampling"]["maxTokens"], 4096)

    async def test_commit_direct_turn_mvu_story_log_and_wechat_bubbles(self):
        self._seed_card_and_preset()
        raw_reply = (
            "<thinking>先观察旅人的反应再回答。</thinking>\n"
            "「这封信来自边境哨所。」艾琳娜压低声音，将火漆印章转向你。\n"
            "<UpdateVariable>_.assign('好感度', 25); _.assign('金币', 80)</UpdateVariable>\n"
            "<memory_summary>艾琳娜透露信件来自边境哨所。</memory_summary>\n"
            "<options>\n"
            "1. 请求同行前往哨所\n"
            "2. 核对火漆印章真伪\n"
            "3. 先去酒馆打听风声\n"
            "</options>"
        )
        committed = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={
                "storyKey": "knight-card",
                "userInput": "2\n【已选行动】追问昨夜信件的来历",
                "rawReply": raw_reply,
                "thought": "模型原生思考摘要",
                "prefillText": "<story_start>",
            },
        )
        self.assertTrue(committed.get("ok"), committed)
        self.assertTrue(committed.get("hasNewTurn"))
        self.assertEqual(committed.get("turnIndex"), 1)
        bubbles = committed.get("formattedMessages")
        self.assertIsInstance(bubbles, list)
        self.assertGreaterEqual(len(bubbles), 1)
        joined = "\n\n".join(bubbles)
        self.assertIn("这封信来自边境哨所", joined)
        self.assertIn("请求同行前往哨所", joined)
        self.assertIn("核对火漆印章真伪", joined)
        self.assertIn("先去酒馆打听风声", joined)
        self.assertNotIn("UpdateVariable", joined)

        # Verify StoryTurn persisted & session MVU updated
        turns = [
            json.loads(line)
            for line in (self.data / "stories/knight-card.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["statData"]["好感度"], 25)
        self.assertEqual(turns[0]["statData"]["金币"], 80)
        self.assertEqual(turns[0]["memorySummary"], "艾琳娜透露信件来自边境哨所。")
        self.assertEqual(len(turns[0]["options"]), 3)
        self.assertIn("模型原生思考摘要", turns[0]["thought"])

        sess = json.loads((self.data / "sessions/default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess["statData"]["好感度"], 25)
        self.assertEqual(sess["directorTurnState"], "committed")
        self.assertEqual(len(sess["latestOptions"]), 3)

    async def test_commit_direct_turn_empty_reply_rejected(self):
        self._seed_card_and_preset()
        committed = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={"storyKey": "knight-card", "userInput": "hi", "rawReply": "   "},
        )
        self.assertFalse(committed.get("ok"))
        self.assertEqual(committed.get("code"), "EMPTY_REPLY")

    async def test_commit_direct_turn_stale_turn_blocks_cross_card_pollution(self):
        self._seed_card_and_preset()
        # Case 1: storyKey mismatch (card/slot switched mid-generation)
        stale_key = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={"storyKey": "other-card", "userInput": "hi", "rawReply": "旧卡回复"},
        )
        self.assertFalse(stale_key.get("ok"))
        self.assertEqual(stale_key.get("code"), "STALE_TURN")
        self.assertFalse((self.data / "stories/other-card.jsonl").exists())

        # Case 2: expectedCardId mismatch
        stale_card = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={
                "storyKey": "knight-card",
                "expectedCardId": "wrong-card",
                "userInput": "hi",
                "rawReply": "旧卡回复",
            },
        )
        self.assertFalse(stale_card.get("ok"))
        self.assertEqual(stale_card.get("code"), "STALE_TURN")

        # Case 3: RP disabled mid-turn (cfg.enabled = False)
        cfg_path = self.data / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["enabled"] = False
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        stale_off = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={"storyKey": "knight-card", "userInput": "hi", "rawReply": "已关闭后回复"},
        )
        self.assertFalse(stale_off.get("ok"))
        self.assertEqual(stale_off.get("code"), "STALE_TURN")
        self.assertFalse((self.data / "stories/knight-card.jsonl").exists())


class TestRpDirectTransport(DirectRpFixture):
    def test_url_validation_and_normalization(self):
        self.assertEqual(
            rp_direct.normalize_openai_completions_url("http://127.0.0.1:8080"),
            "http://127.0.0.1:8080/v1/chat/completions",
        )
        self.assertEqual(
            rp_direct.normalize_openai_completions_url("https://api.example.com/v1/"),
            "https://api.example.com/v1/chat/completions",
        )
        self.assertEqual(
            rp_direct.normalize_openai_completions_url("https://proxy.example.com/magpie/v1"),
            "https://proxy.example.com/magpie/v1/chat/completions",
        )
        self.assertEqual(
            rp_direct.normalize_openai_completions_url("https://api.example.com/v1/chat/completions"),
            "https://api.example.com/v1/chat/completions",
        )
        self.assertEqual(
            rp_direct.normalize_openai_completions_url("https://api.example.com/v1/chat"),
            "https://api.example.com/v1/chat/completions",
        )
        self.assertEqual(
            rp_direct.build_gemini_endpoint("https://generativelanguage.googleapis.com", "models/gemini-2.5-pro"),
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent",
        )
        self.assertIn("%3A", rp_direct.build_gemini_endpoint("", "gemini-2.5-pro:latest").split(":generateContent")[0])
        self.assertNotIn("?key=", rp_direct.build_gemini_endpoint("", "gemini-2.5-pro"))

        for bad in (
            "ftp://example.com/v1",
            "https://user:pass@example.com/v1",
            "https://example.com/v1?key=AIza123456789012345",
            "https://example.com/v1#frag",
            "https://example.com/v1\nX-Injected: 1",
        ):
            with self.assertRaises(ValueError):
                rp_direct.validate_api_url(bad)

    def test_gemini_payload_safety_thinking_and_response_parsing(self):
        msgs = [
            {"role": "system", "content": "sys-1"},
            {"role": "system", "content": "sys-2"},
            {"role": "assistant", "content": "greeting"},
            {"role": "user", "content": "hello"},
            {"role": "system", "content": "layout-guide"},
            {"role": "assistant", "content": "<story_start>"},
        ]
        p25 = rp_direct.build_gemini_payload(
            msgs,
            model="gemini-2.5-pro",
            effort="medium",
            sampling={"temperature": 0.9, "topP": 0.95, "topK": 50, "maxTokens": 4096},
        )
        self.assertEqual(p25["systemInstruction"]["parts"][0]["text"], "sys-1\n\nsys-2")
        # Leading model gets a leading user turn; trailing assistant prefill folded so contents ends with user
        self.assertEqual(p25["contents"][0]["role"], "user")
        self.assertEqual(p25["contents"][-1]["role"], "user")
        self.assertIn("<story_start>", "".join(p["text"] for p in p25["contents"][-1]["parts"]))
        # Only 4 standard safety categories (no deprecated HARM_CATEGORY_CIVIC_INTEGRITY)
        self.assertEqual(len(p25["safetySettings"]), 4)
        self.assertTrue(all(s["threshold"] == "BLOCK_NONE" for s in p25["safetySettings"]))
        self.assertFalse(any(s["category"] == "HARM_CATEGORY_CIVIC_INTEGRITY" for s in p25["safetySettings"]))
        self.assertEqual(
            p25["generationConfig"]["thinkingConfig"],
            {"thinkingBudget": 8192, "includeThoughts": True},
        )
        # P1-6: thinkingBudget > 0 automatically boosts maxOutputTokens above budget + 4096
        self.assertGreaterEqual(p25["generationConfig"]["maxOutputTokens"], 8192 + 4096)

        # P0-1: gemini-2.5-pro forbids thinkingBudget=0; effort="off" omits thinkingConfig on pro, allows 0 on flash
        p25_pro_off = rp_direct.build_gemini_payload(msgs, model="gemini-2.5-pro", effort="off")
        self.assertNotIn("thinkingConfig", p25_pro_off["generationConfig"])
        p25_flash_off = rp_direct.build_gemini_payload(msgs, model="gemini-2.5-flash", effort="off")
        self.assertEqual(p25_flash_off["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})

        p3 = rp_direct.build_gemini_payload(msgs, model="gemini-3-pro-preview", effort="high")
        self.assertEqual(
            p3["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "HIGH", "includeThoughts": True},
        )
        p3_flash_off = rp_direct.build_gemini_payload(msgs, model="gemini-3-flash-preview", effort="off")
        self.assertEqual(
            p3_flash_off["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "MINIMAL", "includeThoughts": False},
        )

        # Response parsing separates thought vs body
        text, thought = rp_direct.parse_gemini_response({
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {"text": "内心推演", "thought": True},
                        {"text": "正式剧情回复。"},
                    ]
                },
            }]
        })
        self.assertEqual(text, "正式剧情回复。")
        self.assertEqual(thought, "内心推演")

        with self.assertRaises(rp_direct.DirectRpApiError) as cm:
            rp_direct.parse_gemini_response({"promptFeedback": {"blockReason": "SAFETY"}})
        self.assertEqual(cm.exception.category, ErrorCategory.PERMISSION)

    def test_openai_payload_and_response_parsing(self):
        p = rp_direct.build_openai_payload(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            model="claude-sonnet-4",
            effort="high",
            sampling={"temperature": 0.7, "topP": 0.9, "maxTokens": 2048, "presencePenalty": 0.1},
        )
        self.assertFalse(p["stream"])
        self.assertEqual(p["reasoning_effort"], "high")
        self.assertEqual(p["max_tokens"], 2048)

        p_off = rp_direct.build_openai_payload(
            [{"role": "user", "content": "u"}],
            model="gpt-4o",
            effort="off",
        )
        self.assertNotIn("reasoning_effort", p_off)

        text, thought = rp_direct.parse_openai_response({
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "reasoning_content": "逐步分析剧情",
                    "content": "她推开木门走了进来。",
                },
            }]
        })
        self.assertEqual(text, "她推开木门走了进来。")
        self.assertEqual(thought, "逐步分析剧情")

    async def test_gemini_header_key_429_retry_and_secret_redaction(self):
        secret = "AIza" + "SySecretKeyValue1234567890"
        seen_headers: list[dict] = []
        seen_urls: list[str] = []
        attempts = {"n": 0}

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, *, headers=None, json=None):
                attempts["n"] += 1
                seen_urls.append(url)
                seen_headers.append(dict(headers or {}))
                req = httpx.Request("POST", url)
                if attempts["n"] == 1:
                    return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"message": "rate limited"}}, request=req)
                return httpx.Response(
                    200,
                    json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "重试后成功"}]}}]},
                    request=req,
                )

        cfg = rp_direct.ResolvedRpApiConfig(**{
            "provider": "gemini",
            "base_url": "https://generativelanguage.googleapis.com",
            "base_url_source": "默认",
            "api_key": secret,
            "api_key_source": "配置",
            "model": "gemini-2.5-pro",
            "model_source": "默认",
            "effort": "low",
            "effort_source": "配置",
        })
        with mock.patch.object(rp_direct.httpx, "AsyncClient", FakeAsyncClient):
            with mock.patch.object(rp_direct.asyncio, "sleep", mock.AsyncMock()) as sleep_mock:
                reply, thought = await rp_direct.call_direct_llm(cfg, [{"role": "user", "content": "hi"}])

        self.assertEqual(reply, "重试后成功")
        self.assertEqual(thought, "")
        self.assertEqual(attempts["n"], 2)
        sleep_mock.assert_awaited_once_with(0.0)
        self.assertEqual(seen_headers[0]["x-goog-api-key"], secret)
        self.assertNotIn(secret, seen_urls[0])
        self.assertNotIn("key=", seen_urls[0])

        # Error redaction must never expose secret
        fake_sk = "sk-" + "abcdefghijklmnop"
        raw_err = f"401 Unauthorized Bearer {fake_sk} x-goog-api-key: {secret} ?key={secret}"
        redacted = rp_direct.redact_secrets(raw_err, (secret,))
        self.assertNotIn(secret, redacted)
        self.assertNotIn(fake_sk, redacted)

    async def test_openai_reasoning_effort_400_fallback_and_loopback_trust_env(self):
        seen_trust_env: list[bool] = []
        seen_payloads: list[dict] = []

        class FakeAsyncClient:
            def __init__(self, *args, trust_env=True, **kwargs):
                seen_trust_env.append(trust_env)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, *, headers=None, json=None):
                seen_payloads.append(dict(json or {}))
                req = httpx.Request("POST", url)
                if "reasoning_effort" in (json or {}):
                    return httpx.Response(
                        400,
                        json={"error": {"message": "Unknown parameter: reasoning_effort"}},
                        request=req,
                    )
                return httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "降级成功"}}]},
                    request=req,
                )

        cfg = rp_direct.ResolvedRpApiConfig(**{
            "provider": "openai",
            "base_url": "http://127.0.0.1:8080",
            "base_url_source": "配置",
            "api_key": "sk-" + "localmagpie123456",
            "api_key_source": "配置",
            "model": "magpie-rp",
            "model_source": "配置",
            "effort": "high",
            "effort_source": "配置",
        })
        with mock.patch.object(rp_direct.httpx, "AsyncClient", FakeAsyncClient):
            reply, _ = await rp_direct.call_direct_llm(cfg, [{"role": "user", "content": "hi"}])

        self.assertEqual(reply, "降级成功")
        self.assertEqual(len(seen_payloads), 2)
        self.assertIn("reasoning_effort", seen_payloads[0])
        self.assertNotIn("reasoning_effort", seen_payloads[1])
        self.assertTrue(all(te is False for te in seen_trust_env))

    def test_env_fallback_and_prefs_precedence_no_env_pinning_and_0600_mode(self):
        with mock.patch.dict(os.environ, {
            "WECHATBRIDGE_RP_PROVIDER": "gemini",
            "GEMINI_API_KEY": "AIza" + "SyEnvFallbackKey1234",
            "WECHATBRIDGE_RP_GEMINI_MODEL": "gemini-2.5-flash",
            "WECHATBRIDGE_RP_THINKING": "low",
        }):
            # P2-11: saving unrelated prefs must NOT pin WECHATBRIDGE_RP_PROVIDER into prefs.json
            prefs.save_prefs(prefs.default_prefs())
            prefs_file = self.session / "prefs.json"
            raw_disk = json.loads(prefs_file.read_text(encoding="utf-8"))
            self.assertEqual(raw_disk["rp_api"]["provider"], "")
            # P1-5: prefs.json permissions tightened to 0600
            if os.name == "posix":
                mode = prefs_file.stat().st_mode & 0o777
                self.assertEqual(mode, 0o600)

            cfg = rp_direct.resolve_rp_api_config(prefs.load_prefs())
            self.assertEqual(cfg.provider, "gemini")
            self.assertEqual(cfg.api_key, "AIza" + "SyEnvFallbackKey1234")
            self.assertEqual(cfg.model, "gemini-2.5-flash")
            self.assertEqual(cfg.effort, "low")

            # Explicit prefs override env
            p = prefs.default_prefs()
            p["rp_api"]["provider"] = "gemini"
            p["rp_api"]["gemini"]["api_key"] = "AIza" + "SyPrefsKey99999999"
            p["rp_api"]["gemini"]["model"] = "gemini-3-pro-preview"
            cfg2 = rp_direct.resolve_rp_api_config(p)
            self.assertEqual(cfg2.api_key, "AIza" + "SyPrefsKey99999999")
            self.assertEqual(cfg2.model, "gemini-3-pro-preview")


class TestRpDirectSlashAndMainFlow(DirectRpFixture):
    async def test_slash_rp_engine_model_thinking_api_and_slot_isolation(self):
        gem_secret = "AIza" + "SyGeminiSlotSecret9x2f"
        oai_secret = "sk-" + "magpieSecretToken1234"
        # Configure gemini slot
        r1 = await tavern_rp.handle_rp_command("engine gemini", str(self.session))
        self.assertIn("gemini", r1)
        r2 = await tavern_rp.handle_rp_command(f"api key {gem_secret}", str(self.session))
        self.assertIn("AIza***9x2f", r2)
        self.assertNotIn(gem_secret, r2)
        r3 = await tavern_rp.handle_rp_command("model gemini-2.5-pro", str(self.session))
        self.assertIn("gemini-2.5-pro", r3)
        r4 = await tavern_rp.handle_rp_command("thinking high", str(self.session))
        self.assertIn("high", r4)

        # Switch to openai/magpie and configure independently
        await tavern_rp.handle_rp_command("engine openai", str(self.session))
        r5 = await tavern_rp.handle_rp_command("api url http://127.0.0.1:8080/v1", str(self.session))
        self.assertIn("http://127.0.0.1:8080/v1", r5)
        r6 = await tavern_rp.handle_rp_command(f"api key {oai_secret}", str(self.session))
        self.assertIn("sk-***1234", r6)
        self.assertNotIn(oai_secret, r6)
        await tavern_rp.handle_rp_command("api model deepseek-reasoner", str(self.session))
        await tavern_rp.handle_rp_command("api effort medium", str(self.session))

        status_oai = await tavern_rp.handle_rp_command("api status", str(self.session))
        self.assertIn("openai", status_oai)
        self.assertIn("sk-***1234", status_oai)
        self.assertNotIn(oai_secret, status_oai)

        # Switching back to gemini preserves gemini slot untouched
        await tavern_rp.handle_rp_command("engine gemini", str(self.session))
        status_gem = await tavern_rp.handle_rp_command("api status", str(self.session))
        self.assertIn("gemini-2.5-pro", status_gem)
        self.assertIn("AIza***9x2f", status_gem)
        self.assertIn("high", status_gem)
        self.assertNotIn(gem_secret, status_gem)

        # `/rp api test` works with mocked LLM, uses maxTokens >= 1024, does not force effort="off", never leaks key
        probe_calls: list[tuple] = []

        async def fake_probe(cfg, msgs, **kwargs):
            probe_calls.append((cfg, kwargs))
            return ("OK", "")

        with mock.patch.object(rp_direct, "call_direct_llm", side_effect=fake_probe):
            test_card = await tavern_rp.handle_rp_command("api test", str(self.session))
        self.assertIn("RP 直连测试通过", test_card)
        self.assertNotIn(gem_secret, test_card)
        self.assertEqual(probe_calls[0][0].effort, "high")
        self.assertGreaterEqual(probe_calls[0][1]["sampling"]["maxTokens"], 1024)

    async def test_direct_rp_works_on_non_agy_backend_and_survives_backend_switch(self):
        # Daily backend is codex, NOT agy
        prefs.update_active_prefs(backend="codex")
        await tavern_rp.handle_rp_command("engine gemini", str(self.session))
        await tavern_rp.handle_rp_command("api key " + "AIza" + "SyCodexBackendKey1234", str(self.session))

        with mock.patch.object(tavern_rp, "call_tavern", mock.AsyncMock(return_value={
            "ok": True,
            "activeCardName": "艾琳娜",
            "slotId": "default",
            "turnCount": 0,
        })):
            on_reply = await tavern_rp.handle_rp_command("on", str(self.session))
        self.assertIn("酒馆 RP 已开启", on_reply)
        self.assertTrue(tavern_rp.is_rp_mode_active())
        self.assertTrue(tavern_rp.is_direct_rp_active())

        # Switching daily backend to grok must NOT disable direct RP
        fake_client = mock.AsyncMock()
        await slash_meta._handle_slash(fake_client, "/backend grok", "tok1")
        self.assertTrue(tavern_rp.is_rp_mode_active())
        self.assertTrue(tavern_rp.is_direct_rp_active())

        # main._run_llm_with_guard routes directly to direct RP instead of codex/grok/agy
        self._seed_card_and_preset()
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(return_value=("艾琳娜点头回应。\n<options>\n1. 继续前进\n</options>", "思考中")),
        ):
            res = await wb_main._run_llm_with_guard(fake_client, "u1", "tok1", "你好")
        self.assertEqual(res.status, RunStatus.OK)
        self.assertEqual(res.backend, "rp-gemini")
        self.assertIn("艾琳娜点头回应", res.text)

        # P2-8: commit-direct-turn failure must NOT silently leak raw reply as RunStatus.OK
        async def fake_call_tavern(cmd, *args, **kwargs):
            if cmd == "assemble-direct-messages":
                return {
                    "ok": True,
                    "storyKey": "knight-card",
                    "resolvedUserInput": "hi",
                    "messages": [{"role": "user", "content": "hi"}],
                    "prefillText": "",
                    "sampling": {},
                }
            return {"ok": False, "code": "STALE_TURN", "message": "已变更"}

        with mock.patch.object(tavern_rp, "call_tavern", side_effect=fake_call_tavern):
            with mock.patch.object(rp_direct, "call_direct_llm", mock.AsyncMock(return_value=("<UpdateVariable>secret</UpdateVariable>", ""))):
                stale_res = await tavern_rp.run_direct_rp_turn("hi", str(self.session))
        self.assertNotIn("UpdateVariable", stale_res.text)
        self.assertIn("变更", stale_res.text)

    async def test_message_flow_redacts_rp_api_key_in_logs_and_skips_ref_index(self):
        secret = "sk-" + "SuperSecretKeyNeverLog9999"
        self.assertEqual(
            prefs.redact_rp_api_key_command(f"/rp api key {secret}"),
            "/rp api key sk-***9999",
        )
        # P2-12: extra tokens / spaces after `/rp api key` must all be redacted
        multi_secret = "AIza" + "SyExtraArgLeak99887766"
        redacted_multi = prefs.redact_rp_api_key_command(f"/rp api key gemini {multi_secret}")
        self.assertNotIn(multi_secret, redacted_multi)
        self.assertEqual(
            prefs.redact_rp_api_key_command("/rp api key clear"),
            "/rp api key clear",
        )

        # P1-4: _record_inbound_ref_ids skips `/rp api key` even when RP mode is OFF
        self.assertFalse(tavern_rp.is_rp_mode_active())
        msg = {
            "from_user_id": "u1",
            "context_token": "tok1",
            "message_id": 123456,
            "item_list": [{"type": 1, "text_item": {"text": f"/rp api key {secret}"}}],
        }
        message_flow._record_inbound_ref_ids(msg, (f"/rp api key {secret}", None, None, None, None, False))
        ref_file = Path(config.instance_path("ref_index"))
        if ref_file.exists():
            self.assertNotIn(secret, ref_file.read_text(encoding="utf-8"))

        # Verify message_flow logs redacted text only
        fake_client = mock.AsyncMock()
        fake_client.send_message = mock.AsyncMock(return_value=mock.MagicMock(ok=True, ret=0, msg_id="m1"))
        with self.assertLogs("wechatbridge", level=logging.INFO) as cm:
            with mock.patch.object(message_flow, "_handle_slash", mock.AsyncMock(return_value=message_flow._HANDLED)):
                await message_flow._process_message_body_inner(fake_client, msg)
        joined_logs = "\n".join(cm.output)
        self.assertNotIn(secret, joined_logs)
        self.assertIn("sk-***9999", joined_logs)



    async def test_v1260_direct_retry_no_arg_unwraps_numeric_choice_and_override_rewrites(self):
        self._seed_card_and_preset()
        prefs.update_active_prefs(rp_mode=True)
        await tavern_rp.handle_rp_command("engine openai", str(self.session))
        await tavern_rp.handle_rp_command("api url http://127.0.0.1:8080/v1", str(self.session))
        await tavern_rp.handle_rp_command("api key " + "sk-" + "v1260RetryKey1111", str(self.session))
        await tavern_rp.handle_rp_command("api model group/teller", str(self.session))

        # Turn 1: produce options including Turn #21 emoji-before-number style
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(
                return_value=(
                    "艾琳娜推开半掩的石室木门。\n"
                    "<UpdateVariable>_.assign('好感度', 18)</UpdateVariable>\n"
                    "<options>\n"
                    "<option>😏 1. [先探储油间]：拎着火把先去左侧储油间搜刮物资</option>\n"
                    "<option>🧐 2. [细查双头蛇]：蹲下检查石台上的双头蛇浮雕凹槽</option>\n"
                    "</options>",
                    "",
                )
            ),
        ):
            r1 = await tavern_rp.run_direct_rp_turn("推开石室大门", str(self.session))
        self.assertEqual(r1.status, RunStatus.OK)

        # Turn 2: user picks shortcut "1", persisting "1\n【已选行动】..."
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(
                return_value=(
                    "你走进储油间，旧油桶散发松脂味。\n<UpdateVariable>_.assign('好感度', 22)</UpdateVariable>",
                    "",
                )
            ),
        ):
            r2 = await tavern_rp.run_direct_rp_turn("1", str(self.session))
        self.assertEqual(r2.status, RunStatus.OK)

        story_file = self.data / "stories" / "knight-card.jsonl"
        turns_before = [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(turns_before), 2)
        self.assertIn("【已选行动】", turns_before[1]["userMessage"])

        # 1) No-arg /retry via slash_meta._handle_slash must unwrap full action text (NOT bare "1")
        captured_messages = []

        async def fake_retry_llm(cfg, messages, **kwargs):
            captured_messages.append(messages)
            return (
                "重刷后的第二幕：储油间暗格里藏着银钥匙。\n"
                "<UpdateVariable>_.assign('好感度', 26)</UpdateVariable>\n"
                "<options>\n<option>1. [取走钥匙]：收起银钥匙返回走廊</option>\n</options>",
                "",
            )

        fake_client = mock.AsyncMock()
        with mock.patch.object(rp_direct, "call_direct_llm", side_effect=fake_retry_llm):
            retry_res = await slash_meta._handle_slash(fake_client, "/retry", "tok1")
        self.assertEqual(retry_res.status, RunStatus.OK)
        self.assertIn("重刷后的第二幕：储油间暗格里藏着银钥匙", retry_res.text)
        self.assertTrue(len(captured_messages) == 1)
        sent_joined = "\n".join(str(m.get("content", "")) for m in captured_messages[0])
        self.assertIn("拎着火把先去左侧储油间搜刮物资", sent_joined)

        turns_after_no_arg = [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(turns_after_no_arg), 2)
        self.assertNotIn("【已选行动】", turns_after_no_arg[1]["userMessage"])
        self.assertIn("拎着火把先去左侧储油间搜刮物资", turns_after_no_arg[1]["userMessage"])
        self.assertEqual(turns_after_no_arg[1]["statData"].get("好感度"), 26)

        # 2) /reroll <新内容> replaces turn #2 with modified user prompt
        captured_messages.clear()

        async def fake_reroll_llm(cfg, messages, **kwargs):
            captured_messages.append(messages)
            return ("改词后的第二幕：你转身检查双头蛇石台。\n<UpdateVariable>_.assign('好感度', 30)</UpdateVariable>", "")

        with mock.patch.object(rp_direct, "call_direct_llm", side_effect=fake_reroll_llm):
            reroll_res = await slash_meta._handle_slash(fake_client, "/reroll 拔剑戒备并检查双头蛇石台", "tok1")
        self.assertEqual(reroll_res.status, RunStatus.OK)
        self.assertIn("改词后的第二幕：你转身检查双头蛇石台", reroll_res.text)
        turns_after_override = [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(turns_after_override), 2)
        self.assertEqual(turns_after_override[1]["userMessage"], "拔剑戒备并检查双头蛇石台")
        self.assertEqual(turns_after_override[1]["statData"].get("好感度"), 30)

    async def test_v1260_direct_retry_lossless_restore_on_error_and_cancelled_stop(self):
        self._seed_card_and_preset()
        prefs.update_active_prefs(rp_mode=True)
        await tavern_rp.handle_rp_command("engine openai", str(self.session))
        await tavern_rp.handle_rp_command("api url http://127.0.0.1:8080/v1", str(self.session))
        await tavern_rp.handle_rp_command("api key " + "sk-" + "v1260RestoreKey2222", str(self.session))
        await tavern_rp.handle_rp_command("api model group/teller", str(self.session))

        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(return_value=("第一幕内容。\n<UpdateVariable>_.assign('好感度', 15)</UpdateVariable>", "")),
        ):
            await tavern_rp.run_direct_rp_turn("第一幕输入", str(self.session))
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(
                return_value=(
                    "第二幕珍贵存档。\n<UpdateVariable>_.assign('好感度', 25)</UpdateVariable>\n"
                    "<options>\n<option>1. [守护]：握紧长剑</option>\n</options>",
                    "",
                )
            ),
        ):
            await tavern_rp.run_direct_rp_turn("第二幕输入", str(self.session))

        story_file = self.data / "stories" / "knight-card.jsonl"
        sess_file = self.data / "sessions" / "default.json"
        snap_turns = [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        snap_sess = json.loads(sess_file.read_text(encoding="utf-8"))
        self.assertEqual(len(snap_turns), 2)
        self.assertEqual(snap_sess["statData"].get("好感度"), 25)

        # 1) LLM HTTP 503 failure -> auto restore-retry-turn with user notice
        err_503 = rp_direct.DirectRpApiError(
            "上游服务暂时不可用（HTTP 503）",
            category=ErrorCategory.NETWORK,
            http_status=503,
        )
        with mock.patch.object(rp_direct, "call_direct_llm", mock.AsyncMock(side_effect=err_503)):
            failed_res = await slash_meta._handle_slash(mock.AsyncMock(), "/retry 尝试重刷", "tok1")
        self.assertFalse(failed_res.ok)
        self.assertIn("已为你自动恢复原楼层，历史进度未丢失", failed_res.text)
        self.assertEqual(
            [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()],
            snap_turns,
        )
        self.assertEqual(json.loads(sess_file.read_text(encoding="utf-8"))["statData"], snap_sess["statData"])
        self.assertEqual(json.loads(sess_file.read_text(encoding="utf-8"))["turnCount"], 2)

        # 2) CancelledError (/stop) during LLM generation -> shielded restore completes losslessly
        llm_started = asyncio.Event()

        async def slow_llm(*args, **kwargs):
            llm_started.set()
            await asyncio.sleep(10)
            return ("不应到达", "")

        with mock.patch.object(rp_direct, "call_direct_llm", side_effect=slow_llm):
            task = asyncio.create_task(slash_meta._handle_slash(mock.AsyncMock(), "/retry", "tok1"))
            await asyncio.wait_for(llm_started.wait(), timeout=5.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(
            [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()],
            snap_turns,
        )
        self.assertEqual(json.loads(sess_file.read_text(encoding="utf-8"))["statData"], snap_sess["statData"])
        self.assertEqual(json.loads(sess_file.read_text(encoding="utf-8"))["turnCount"], 2)

        # 3) P1 regression: CancelledError right during prepare-retry window -> shielded prepare + immediate restore
        orig_call_tavern = tavern_rp.call_tavern
        prep_entered = asyncio.Event()

        async def delayed_prep_call_tavern(cmd, *args, **kwargs):
            if cmd == "prepare-retry":
                prep_entered.set()
                await asyncio.sleep(0.05)
            return await orig_call_tavern(cmd, *args, **kwargs)

        with mock.patch.object(tavern_rp, "call_tavern", side_effect=delayed_prep_call_tavern):
            prep_cancel_task = asyncio.create_task(slash_meta._handle_slash(mock.AsyncMock(), "/retry", "tok1"))
            await asyncio.wait_for(prep_entered.wait(), timeout=5.0)
            prep_cancel_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await prep_cancel_task

        self.assertEqual(
            [json.loads(line) for line in story_file.read_text(encoding="utf-8").splitlines() if line.strip()],
            snap_turns,
        )
        self.assertEqual(json.loads(sess_file.read_text(encoding="utf-8"))["turnCount"], 2)

    async def test_v1260_direct_retry_stale_restore_and_commit_expected_turn_count_guard(self):
        self._seed_card_and_preset()
        prefs.update_active_prefs(rp_mode=True)
        await tavern_rp.handle_rp_command("engine openai", str(self.session))
        await tavern_rp.handle_rp_command("api url http://127.0.0.1:8080/v1", str(self.session))
        await tavern_rp.handle_rp_command("api key " + "sk-" + "v1260StaleKey3333", str(self.session))
        await tavern_rp.handle_rp_command("api model group/teller", str(self.session))

        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(return_value=("第一楼剧情。", "")),
        ):
            await tavern_rp.run_direct_rp_turn("开局动作", str(self.session))
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(return_value=("第二楼剧情。", "")),
        ):
            await tavern_rp.run_direct_rp_turn("第二动作", str(self.session))

        # 1) P1 regression: concurrent rollback on same storyKey during run_direct_rp_turn triggers STALE_TURN
        async def rollback_mid_llm(*args, **kwargs):
            rb = await tavern_rp.call_tavern("slash", "--text", "/rollback", session_dir=str(self.session))
            self.assertTrue(rb.get("ok") and rb.get("resetAgySession"))
            return ("过期的第三楼生成结果", "")

        with mock.patch.object(rp_direct, "call_direct_llm", side_effect=rollback_mid_llm):
            stale_commit_res = await tavern_rp.run_direct_rp_turn("第三动作", str(self.session))
        self.assertIn("本轮已取消写入", stale_commit_res.text)
        story_file = self.data / "stories" / "knight-card.jsonl"
        self.assertEqual(len(story_file.read_text(encoding="utf-8").splitlines()), 1)

        # Add back a second turn so we can test mid-retry card switch STALE_RESTORE
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(return_value=("新的第二楼剧情。", "")),
        ):
            await tavern_rp.run_direct_rp_turn("重做第二动作", str(self.session))

        other_card = {
            "id": "mage-card",
            "name": "梅林",
            "description": "宫廷法师",
            "personality": "冷静",
            "scenario": "法师塔",
            "firstMessage": "欢迎来到法师塔。",
            "alternateGreetings": [],
        }
        (self.data / "cards" / "mage-card.json").write_text(
            json.dumps(other_card, ensure_ascii=False),
            encoding="utf-8",
        )

        async def switch_card_then_fail(*args, **kwargs):
            cfg_path = self.data / "config.json"
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_data["activeCardId"] = "mage-card"
            cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")
            raise rp_direct.DirectRpApiError("HTTP 502", category=ErrorCategory.NETWORK, http_status=502)

        with mock.patch.object(rp_direct, "call_direct_llm", side_effect=switch_card_then_fail):
            stale_retry_res = await slash_meta._handle_slash(mock.AsyncMock(), "/retry", "tok1")
        self.assertFalse(stale_retry_res.ok)
        # Must NOT falsely claim floor was restored when STALE_RESTORE occurred, nor create mage-card story
        self.assertNotIn("已为你自动恢复原楼层", stale_retry_res.text)
        self.assertFalse((self.data / "stories" / "mage-card.jsonl").exists())


class TestSpresetRuntime(DirectRpFixture):
    def setUp(self):
        super().setUp()
        _write_direct_fake_plugin(self.session / ".gemini" / "config" / "plugins" / "tavern-in-agy")

    def _build_spreset_preset_json(self, *, preset_id: str | None = "meow-test-preset") -> dict:
        spreset_ext = {
            "ToolBindings": {
                "soliumbra_reply": {
                    "enabled": True,
                    "form": {
                        "name": "soliumbra_reply",
                        "description": "Structured narrative reply tool",
                        "parameters": [
                            {"name": "think", "type": "string", "required": False},
                            {"name": "content", "type": "string", "required": True},
                        ],
                    },
                }
            },
            "FinalRequestProcessing": {
                "enabled": True,
                "script": (
                    "function({ request }) {"
                    "  const next = { ...request };"
                    "  delete next.reasoning_effort;"
                    "  next.tool_choice = 'required';"
                    "  next.toolConfig = { functionCallingConfig: { mode: 'ANY' } };"
                    "  next.stop = ['</halt>'];"
                    "  next.messages = ["
                    "    ...(request.messages || []),"
                    "    {"
                    "      role: 'assistant',"
                    "      content: null,"
                    "      thoughtSignature: 'sig-abc',"
                    "      extra_content: { google: { thought_signature: 'sig-abc' } },"
                    "      tool_calls: [{ id: 'call_hist_1', type: 'function', function: { name: 'soliumbra_reply', arguments: '{\"content\":\"prev\"}' } }],"
                    "    },"
                    "    { role: 'tool', tool_call_id: 'call_hist_1', name: 'soliumbra_reply', content: 'ok' },"
                    "  ];"
                    "  return next;"
                    "}"
                ),
            },
            "OutputPreprocessing": {
                "enabled": True,
                "script": (
                    "function({ buffer }) {"
                    "  return String(buffer || '').replace(/<think>[\\s\\S]*?<\\/think>/gi, '');"
                    "}"
                ),
                "toolCallFormatter": {
                    "enabled": True,
                    "script": (
                        "function({ calls }) {"
                        "  const call = (calls || []).find(c => c.name === 'soliumbra_reply');"
                        "  if (!call) throw new Error('External tool call passthrough');"
                        "  const rawArgs = typeof call.arguments === 'string' ? JSON.parse(call.arguments) : (call.arguments || {});"
                        "  const t = rawArgs.think ? `<think_nya>${rawArgs.think}</think_nya><!--</think>-->` : '';"
                        "  return `${t}<game>${rawArgs.content || ''}</game>`;"
                        "}"
                    ),
                },
            },
            "RegexBinding": {
                "regexes": [
                    {
                        "id": "prompt-clean",
                        "scriptName": "Strip prompt marker",
                        "findRegex": "/<<<STRIP_ME>>>/g",
                        "replaceString": "",
                        "promptOnly": True,
                        "disabled": False,
                    }
                ]
            },
        }
        payload = {
            "name": "Meow Test Preset",
            "temperature": 0.9,
            "top_p": 0.95,
            "top_k": 40,
            "openai_max_tokens": 2048,
            "prompts": [
                {"identifier": "sys-head", "role": "system", "enabled": True, "content": "扮演 {{char}}"},
                {"identifier": "charDescription", "marker": True, "role": "system", "enabled": True},
                {"identifier": "chatHistory", "marker": True, "role": "system", "enabled": True},
                {"identifier": "prefill", "role": "assistant", "enabled": True, "content": "<prefill_tag>"},
            ],
            "extensions": {
                "SPreset": spreset_ext,
                "regex_scripts": [
                    {
                        "id": "html-collapse",
                        "scriptName": "HTML Collapse Bar",
                        "findRegex": "/(.+)/s",
                        "replaceString": "<!doctype html><html><details><summary>折叠</summary>$1</details></html>",
                        "disabled": False,
                        "placement": [2],
                    }
                ],
            },
        }
        if preset_id is not None:
            payload["id"] = preset_id
        return payload

    async def test_spreset_import_persists_0600_and_blocks_path_traversal(self):
        self._seed_card_and_preset()
        preset_file = self.root / "meow.json"
        preset_data = self._build_spreset_preset_json(preset_id="meow-safe-1")
        preset_file.write_text(json.dumps(preset_data, ensure_ascii=False), encoding="utf-8")

        res = await tavern_rp.call_tavern(
            "import-card",
            "--file",
            str(preset_file),
            "--kind",
            "file",
            "--name",
            "meow.json",
            session_dir=str(self.session),
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("assetType"), "preset")
        self.assertTrue(res.get("hasSpreset"))

        spreset_path = self.data / "spreset" / "meow-safe-1.json"
        self.assertTrue(spreset_path.exists())
        if os.name == "posix":
            self.assertEqual(spreset_path.stat().st_mode & 0o777, 0o600)
        saved = json.loads(spreset_path.read_text(encoding="utf-8"))
        self.assertIn("ToolBindings", saved)
        self.assertIn("FinalRequestProcessing", saved)

        # try_handle_rp_media surfaces SPreset loaded note
        card_text = await tavern_rp.try_handle_rp_media(
            str(preset_file),
            file_name="meow.json",
            kind="file",
            caption="",
            session_dir=str(self.session),
        )
        self.assertIsNotNone(card_text)
        self.assertIn("已自动加载 SPreset 请求改包规则", card_text)

        # Path traversal preset id must be refused without escaping spreset/
        evil_file = self.root / "evil.json"
        evil_data = self._build_spreset_preset_json(preset_id="../escaped-secret")
        evil_file.write_text(json.dumps(evil_data, ensure_ascii=False), encoding="utf-8")
        evil_res = await tavern_rp.call_tavern(
            "import-card",
            "--file",
            str(evil_file),
            "--kind",
            "file",
            "--name",
            "evil.json",
            session_dir=str(self.session),
        )
        self.assertTrue(evil_res.get("ok"), evil_res)
        self.assertFalse(evil_res.get("hasSpreset"))
        self.assertFalse((self.data / "escaped-secret.json").exists())

    async def test_assemble_spreset_tool_bindings_and_frp_request_payload(self):
        self._seed_card_and_preset()
        preset_file = self.root / "meow.json"
        preset_file.write_text(
            json.dumps(self._build_spreset_preset_json(preset_id="meow-frp-1"), ensure_ascii=False),
            encoding="utf-8",
        )
        imp = await tavern_rp.call_tavern(
            "import-card",
            "--file",
            str(preset_file),
            "--kind",
            "file",
            "--name",
            "meow.json",
            session_dir=str(self.session),
        )
        self.assertTrue(imp.get("ok") and imp.get("hasSpreset"))

        with mock.patch.dict(os.environ, {"WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS": "1"}, clear=False):
            assembled = await tavern_rp.call_tavern(
                "assemble-direct-messages",
                session_dir=str(self.session),
                stdin_payload={"userInput": "向她打招呼 <<<STRIP_ME>>>", "model": "group/alma"},
            )
        self.assertTrue(assembled.get("ok"), assembled)
        self.assertTrue(assembled.get("hasSpreset"))
        self.assertEqual(assembled.get("prefillText"), "")

        req_payload = assembled.get("requestPayload")
        self.assertIsInstance(req_payload, dict)
        self.assertEqual(req_payload.get("tool_choice"), "required")
        self.assertEqual(req_payload.get("stop"), ["</halt>"])
        self.assertIn("toolConfig", req_payload)
        self.assertNotIn("reasoning_effort", req_payload)
        self.assertNotIn("top_k", req_payload)
        self.assertNotIn("chat_completion_source", req_payload)

        tools = req_payload.get("tools") or []
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["function"]["name"], "soliumbra_reply")

        frp_msgs = req_payload.get("messages") or []
        self.assertFalse(any("<<<STRIP_ME>>>" in str(m.get("content") or "") for m in frp_msgs))
        tool_call_msgs = [m for m in frp_msgs if m.get("tool_calls")]
        self.assertEqual(len(tool_call_msgs), 1)
        self.assertEqual(tool_call_msgs[0].get("thoughtSignature"), "sig-abc")
        self.assertTrue(any(m.get("role") == "tool" and m.get("tool_call_id") == "call_hist_1" for m in frp_msgs))

    async def test_openai_passthrough_toolconfig_400_fallback_and_tool_calls_parse(self):
        req_payload = {
            "model": "placeholder",
            "messages": [
                {"role": "system", "content": "sys"},
                {
                    "role": "assistant",
                    "content": None,
                    "thoughtSignature": "sig-1",
                    "extra_content": {"google": {"thought_signature": "sig-1"}},
                    "tool_calls": [
                        {"id": "c0", "type": "function", "function": {"name": "soliumbra_reply", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c0", "name": "soliumbra_reply", "content": "ok"},
                {"role": "user", "content": "继续"},
            ],
            "tools": [{"type": "function", "function": {"name": "soliumbra_reply", "parameters": {"type": "object"}}}],
            "tool_choice": "required",
            "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
            "stop": ["</halt>"],
        }
        built = rp_direct.build_openai_payload(
            [{"role": "user", "content": "ignored"}],
            model="group/alma",
            effort="high",
            request_payload=req_payload,
        )
        self.assertEqual(built["model"], "group/alma")
        self.assertFalse(built["stream"])
        self.assertNotIn("reasoning_effort", built)
        self.assertEqual(built["tool_choice"], "required")
        self.assertEqual(built["toolConfig"], req_payload["toolConfig"])
        self.assertEqual(built["tools"], req_payload["tools"])
        self.assertEqual(built["messages"][1]["thoughtSignature"], "sig-1")
        self.assertEqual(built["messages"][1]["tool_calls"][0]["id"], "c0")
        self.assertEqual(built["messages"][2]["role"], "tool")

        # content=None + non-empty tool_calls must NOT raise EMPTY_REPLY
        tool_resp = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "先想一步",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "soliumbra_reply",
                                    "arguments": json.dumps({"content": "你好！"}, ensure_ascii=False),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }
        text, thought, calls = rp_direct.parse_openai_response(tool_resp, include_tool_calls=True)
        self.assertEqual(text, "")
        self.assertEqual(thought, "先想一步")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "soliumbra_reply")

        # content=None with NO tool_calls still raises DirectRpApiError
        empty_resp = {"choices": [{"message": {"role": "assistant", "content": None}, "finish_reason": "stop"}]}
        with self.assertRaises(rp_direct.DirectRpApiError):
            rp_direct.parse_openai_response(empty_resp, include_tool_calls=True)

        # HTTP 400 on toolConfig retries once without toolConfig while preserving tools/tool_choice
        sent_payloads: list[dict] = []

        async def fake_post(self_client, url, headers=None, json=None):
            sent_payloads.append(dict(json))
            if len(sent_payloads) == 1:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unknown field: toolConfig"}},
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(200, json=tool_resp, request=httpx.Request("POST", url))

        cfg = rp_direct.ResolvedRpApiConfig(
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            base_url_source="prefs",
            api_key="sk-" + "test-key-1234",
            api_key_source="prefs",
            model="group/alma",
            model_source="prefs",
            effort="high",
            effort_source="prefs",
        )
        with mock.patch.object(httpx.AsyncClient, "post", fake_post):
            r_text, r_thought, r_calls = await rp_direct.call_direct_llm(
                cfg,
                [{"role": "user", "content": "hi"}],
                request_payload=req_payload,
                include_tool_calls=True,
            )
        self.assertEqual(len(sent_payloads), 2)
        self.assertIn("toolConfig", sent_payloads[0])
        self.assertNotIn("toolConfig", sent_payloads[1])
        self.assertIn("tools", sent_payloads[1])
        self.assertEqual(sent_payloads[1].get("tool_choice"), "required")
        self.assertEqual(r_text, "")
        self.assertEqual(len(r_calls), 1)

    async def test_commit_spreset_tool_formatter_output_preprocessing_and_no_html_collapse(self):
        self._seed_card_and_preset()
        preset_file = self.root / "meow.json"
        preset_file.write_text(
            json.dumps(self._build_spreset_preset_json(preset_id="meow-commit-1"), ensure_ascii=False),
            encoding="utf-8",
        )
        imp = await tavern_rp.call_tavern(
            "import-card",
            "--file",
            str(preset_file),
            "--kind",
            "file",
            "--name",
            "meow.json",
            session_dir=str(self.session),
        )
        self.assertTrue(imp.get("ok") and imp.get("hasSpreset"))

        assembled = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "询问现状", "model": "group/alma"},
        )
        self.assertTrue(assembled.get("ok"))

        tool_args = {
            "think": "隐藏猫猫思考",
            "content": (
                "<think>野生思考块</think>"
                "艾琳娜轻笑一声，将长剑归鞘。\n"
                "<status>\n时间：黄昏\n地点：王城广场\n</status>\n"
                "<options>\n1. [试探]：询问王城近况\n2. [休整]：前往酒馆\n</options>"
            ),
        }
        tool_calls = [
            {
                "id": "call_live_1",
                "type": "function",
                "function": {
                    "name": "soliumbra_reply",
                    "arguments": json.dumps(tool_args, ensure_ascii=False),
                },
            }
        ]
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS": "1"}, clear=False):
            committed = await tavern_rp.call_tavern(
                "commit-direct-turn",
                session_dir=str(self.session),
                stdin_payload={
                    "storyKey": assembled["storyKey"],
                    "expectedTurnCount": 0,
                    "userInput": assembled["resolvedUserInput"],
                    "rawReply": "",
                    "thought": "",
                    "toolCalls": tool_calls,
                    "prefillText": "",
                },
            )
        self.assertTrue(committed.get("ok"), committed)
        bubbles = committed.get("formattedMessages") or [committed.get("formattedText", "")]
        joined = "\n".join(bubbles)
        self.assertIn("艾琳娜轻笑一声，将长剑归鞘。", joined)
        self.assertNotIn("<think_nya>", joined)
        self.assertNotIn("隐藏猫猫思考", joined)
        self.assertNotIn("野生思考块", joined)
        self.assertNotIn("<game>", joined)
        self.assertNotIn("</game>", joined)
        self.assertNotIn("<!doctype html>", joined.lower())
        self.assertNotIn("<details>", joined.lower())

        # Pure thinking with empty narrative must return EMPTY_REPLY, never leak <think_nya>
        only_think_calls = [
            {
                "id": "call_live_2",
                "type": "function",
                "function": {
                    "name": "soliumbra_reply",
                    "arguments": json.dumps({"think": "只有思考没有正文", "content": ""}, ensure_ascii=False),
                },
            }
        ]
        with mock.patch.dict(os.environ, {"WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS": "1"}, clear=False):
            empty_commit = await tavern_rp.call_tavern(
                "commit-direct-turn",
                session_dir=str(self.session),
                stdin_payload={
                    "storyKey": assembled["storyKey"],
                    "expectedTurnCount": 1,
                    "userInput": "继续",
                    "rawReply": "",
                    "thought": "",
                    "toolCalls": only_think_calls,
                    "prefillText": "",
                },
            )
        self.assertFalse(empty_commit.get("ok"))
        self.assertEqual(empty_commit.get("code"), "EMPTY_REPLY")

    async def test_plain_preset_without_spreset_zero_regression(self):
        self._seed_card_and_preset()
        plain_file = self.root / "plain.json"
        plain_preset = {
            "id": "plain-preset-1",
            "name": "Plain Preset",
            "temperature": 0.7,
            "prompts": [
                {"identifier": "sys", "role": "system", "enabled": True, "content": "普通系统指令 {{char}}"},
                {"identifier": "chatHistory", "marker": True, "role": "system", "enabled": True},
                {"identifier": "prefill", "role": "assistant", "enabled": True, "content": "<story_start>"},
            ],
        }
        plain_file.write_text(json.dumps(plain_preset, ensure_ascii=False), encoding="utf-8")

        imp = await tavern_rp.call_tavern(
            "import-card",
            "--file",
            str(plain_file),
            "--kind",
            "file",
            "--name",
            "plain.json",
            session_dir=str(self.session),
        )
        self.assertTrue(imp.get("ok"))
        self.assertFalse(imp.get("hasSpreset"))
        self.assertFalse((self.data / "spreset" / "plain-preset-1.json").exists())

        assembled = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "普通对话", "model": "group/alma"},
        )
        self.assertTrue(assembled.get("ok"))
        self.assertFalse(assembled.get("hasSpreset"))
        self.assertIsNone(assembled.get("requestPayload"))
        self.assertEqual(assembled.get("prefillText"), "<story_start>")

        # End-to-end run_direct_rp_turn with OpenAI engine on plain preset
        await tavern_rp.handle_rp_command("engine openai", str(self.session))
        await tavern_rp.handle_rp_command("api url http://127.0.0.1:8080/v1", str(self.session))
        await tavern_rp.handle_rp_command("api key " + "sk-" + "plain-test-9999", str(self.session))
        await tavern_rp.handle_rp_command("api model group/alma", str(self.session))
        with mock.patch.object(
            rp_direct,
            "call_direct_llm",
            mock.AsyncMock(return_value=("艾琳娜回应了你的普通问候。", "", [])),
        ):
            res = await tavern_rp.run_direct_rp_turn("普通对话", str(self.session))
        self.assertEqual(res.status, RunStatus.OK)
        self.assertIn("艾琳娜回应了你的普通问候。", res.text)

    async def test_v1251_direct_commit_and_numeric_choice_expansion_for_unnumbered_xml_options(self):
        self._seed_card_and_preset()
        # Commit a turn whose model output uses unnumbered <option> tags with leading emoji + [label]：
        assembled0 = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "推开石门"},
        )
        self.assertTrue(assembled0.get("ok"), assembled0)

        committed = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={
                "storyKey": assembled0["storyKey"],
                "expectedBeforeCount": 0,
                "expectedBeforeTurnId": "",
                "userInput": "推开石门",
                "rawReply": (
                    "你举着火把凑近半开的石门。\n\n"
                    "<options>\n"
                    "<option>🧐 [稳妥搜刮]：独自上前挑起蓝魔石与怀表，收齐两枚铭牌立刻撤回镇上</option>\n"
                    "<option>🚪 [谨慎探路]：让莱拉退到十步外，自己凑近门缝用火把窥探内部</option>\n"
                    "<option>😏 [调侃解压]：趁战斗刚歇低声安抚同伴顺便商量去留</option>\n"
                    "</options>"
                ),
            },
        )
        self.assertTrue(committed.get("ok"), committed)
        card = committed["formattedMessages"][-1]
        self.assertIn("1. **🧐 [稳妥搜刮]** 独自上前挑起蓝魔石与怀表，收齐两枚铭牌立刻撤回镇上", card)
        self.assertIn("2. **🚪 [谨慎探路]** 让莱拉退到十步外，自己凑近门缝用火把窥探内部", card)
        self.assertIn("3. **😏 [调侃解压]** 趁战斗刚歇低声安抚同伴顺便商量去留", card)
        for bad in ("<option", "</option>", "[[", "]]", "1. 1."):
            self.assertNotIn(bad, card)

        # Next turn: replying "2" expands cleanly via assemble-direct-messages
        assembled2 = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "2"},
        )
        self.assertTrue(assembled2.get("ok"), assembled2)
        self.assertIn("让莱拉退到十步外，自己凑近门缝用火把窥探内部", assembled2.get("resolvedUserInput", ""))
        self.assertNotIn("<option", assembled2.get("resolvedUserInput", ""))

    async def test_v1261_direct_layout_guide_500_chars_and_greeting_history_status_stripping(self):
        self._seed_card_and_preset()
        # Seed card firstMessage with <status> & HTML status card, plus a prior turn with <status>{basic_info|...}
        card_path = self.data / "cards/knight-card.json"
        card_obj = json.loads(card_path.read_text(encoding="utf-8"))
        card_obj["firstMessage"] = (
            "暮色降临，艾琳娜收起长剑望向你。\n"
            "<status>{basic_info|黄昏|王城广场|女骑士|整备出发}</status>\n"
            '<div class="rp_status_card"><p>HP 100 / Gold 50</p></div>'
        )
        raw_card_json = json.dumps(card_obj, ensure_ascii=False)
        card_path.write_text(raw_card_json, encoding="utf-8")

        (self.data / "stories").mkdir(parents=True, exist_ok=True)
        story_path = self.data / "stories/knight-card.jsonl"
        prior_turn = {
            "index": 1,
            "userMessage": "向艾琳娜点头致意",
            "userName": "旅人",
            "narrative": (
                "艾琳娜递出一枚王室徽记。\n\n"
                "<status>{basic_info|入夜|王城东门|女骑士|秘密接头}{quest_info|主线|护送密信}</status>\n"
                "<options>\n"
                "1. [接过]：收好王室徽记\n"
                "2. [询问]：低声追问接头暗号\n"
                "3. [警戒]：留意四周巡逻卫兵\n"
                "</options>"
            ),
        }
        raw_story_jsonl = json.dumps(prior_turn, ensure_ascii=False) + "\n"
        story_path.write_text(raw_story_jsonl, encoding="utf-8")

        assembled = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "询问接头路线"},
        )
        self.assertTrue(assembled.get("ok"), assembled)
        msgs = assembled["messages"]

        # 1) System layout guide matches WECHAT_RP_LAYOUT_GUIDE with ~500-char cap and no-<status> rule
        layout_msgs = [m["content"] for m in msgs if m["role"] == "system" and "微信端排版提示" in m["content"]]
        self.assertEqual(len(layout_msgs), 1)
        self.assertEqual(layout_msgs[0], tavern_rp.WECHAT_RP_LAYOUT_GUIDE)
        self.assertIn("500 字左右（400~600 字）", layout_msgs[0])
        self.assertIn("不要输出 <status>...</status>", layout_msgs[0])
        self.assertNotIn("1200~1800 字", layout_msgs[0])

        # 2) Assistant greeting (Turn #0) and history (Turn #1) have status & options stripped in prompt without mutating disk
        assistant_NonPrefill = [
            m["content"] for m in msgs
            if m["role"] == "assistant" and m["content"] != "<story_start>"
        ]
        self.assertEqual(len(assistant_NonPrefill), 2)
        self.assertIn("暮色降临，艾琳娜收起长剑望向你。", assistant_NonPrefill[0])
        self.assertIn("艾琳娜递出一枚王室徽记。", assistant_NonPrefill[1])
        joined_assistant = "\n".join(assistant_NonPrefill)
        for stripped_tok in ("<status", "basic_info", "quest_info", "HP 100", "rp_status_card", "秘密接头", "<options>"):
            self.assertNotIn(stripped_tok, joined_assistant)
        self.assertEqual(card_path.read_text(encoding="utf-8"), raw_card_json)
        self.assertEqual(story_path.read_text(encoding="utf-8"), raw_story_jsonl)

    async def test_v1261_direct_commit_and_last_strip_status_keep_mvu_and_3_options(self):
        self._seed_card_and_preset()
        plugin_root = self.session / ".gemini" / "config" / "plugins" / "tavern-in-agy"
        (plugin_root / "dist/core/mvu-formatter.js").write_text(
            "export function formatMvuDisplayBlock() { return '**实时状态**\n- 好感度：40'; }\n",
            encoding="utf-8",
        )
        cfg_path = self.data / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["imBridge"] = {
            "outputFormat": {
                "mode": "clean",
                "includeHeader": True,
                "includeThinking": False,
                "includeStats": True,
                "statsDetail": "full",
                "includeOptions": True,
                "style": "prose",
            }
        }
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        assembled0 = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "检查哨所密信"},
        )
        self.assertTrue(assembled0.get("ok"), assembled0)

        committed = await tavern_rp.call_tavern(
            "commit-direct-turn",
            session_dir=str(self.session),
            stdin_payload={
                "storyKey": assembled0["storyKey"],
                "expectedBeforeCount": 0,
                "expectedBeforeTurnId": "",
                "userInput": "检查哨所密信",
                "rawReply": (
                    "▸ `子夜 · 边境哨所`\n\n"
                    "艾琳娜借着烛光展开羊皮卷，指尖点在北门暗渠的标记上。\n\n"
                    "<status>{basic_info|YOUR_IMAGE_URL|子夜|边境哨所|女骑士|研读密信}{equipment_info|银白长剑|王室火漆信}</status>\n"
                    "<UpdateVariable>_.assign('好感度', 40); _.assign('金币', 120)</UpdateVariable>\n"
                    "<options>\n"
                    "1. [潜入]：立刻沿北门暗渠潜入城内\n"
                    "2. [销毁]：记下路线后当场烧毁密信\n"
                    "3. [留守]：先在哨所观察卫兵换防规律\n"
                    "</options>"
                ),
            },
        )
        self.assertTrue(committed.get("ok"), committed)
        bubbles = committed["formattedMessages"]
        self.assertEqual(len(bubbles), 2)
        body, card = bubbles
        self.assertIn("艾琳娜借着烛光展开羊皮卷", body)
        for no_leak in (
            "📋 **状态速览**",
            "**实时状态**",
            "> **状态**",
            "<status",
            "</status>",
            "basic_info",
            "equipment_info",
            "研读密信",
            "银白长剑",
            "UpdateVariable",
        ):
            self.assertNotIn(no_leak, body)
            self.assertNotIn(no_leak, card)
        self.assertTrue(card.startswith("**可选行动**（回复数字或直接输入）"))
        self.assertIn("1. **[潜入]** 立刻沿北门暗渠潜入城内", card)
        self.assertIn("2. **[销毁]** 记下路线后当场烧毁密信", card)
        self.assertIn("3. **[留守]** 先在哨所观察卫兵换防规律", card)

        # /last matches commit-direct-turn bubbles (zero status bar, 3 clean options)
        last_res = await tavern_rp.call_tavern("slash", "--text", "/last", session_dir=str(self.session))
        self.assertEqual(last_res["formattedMessages"], bubbles)

        # Background MVU statData & numeric option expansion remain intact
        sess = json.loads((self.data / "sessions/default.json").read_text(encoding="utf-8"))
        self.assertEqual(sess["statData"]["好感度"], 40)
        self.assertEqual(sess["statData"]["金币"], 120)
        assembled1 = await tavern_rp.call_tavern(
            "assemble-direct-messages",
            session_dir=str(self.session),
            stdin_payload={"userInput": "2"},
        )
        self.assertTrue(assembled1.get("ok"), assembled1)
        self.assertIn("记下路线后当场烧毁密信", assembled1.get("resolvedUserInput", ""))


if __name__ == "__main__":
    unittest.main()
