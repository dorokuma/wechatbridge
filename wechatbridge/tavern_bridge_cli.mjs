#!/usr/bin/env node
// Local JSON protocol. Tavern supplies the parser/storage/formatter; no network here.
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

// Reserve stdout exclusively for the final single-line JSON protocol reply.
const writeStdout = line => process.stdout.write(line + '\n');
console.log = (...args) => console.error(...args);

const root = process.env.WECHATBRIDGE_TAVERN_PLUGIN_ROOT;
const dataDir = process.env.TAVERN_DATA_DIR;
const [command, ...argv] = process.argv.slice(2);
const fail = code => ({ ok: false, code, message: '酒馆操作未完成，请检查角色卡与插件配置。' });
const pngSignature = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const load = name => import(pathToFileURL(path.join(root, 'dist', name + '.js')).href);
// Defence in depth: even a future upstream accidental fetch cannot leave this CLI.
globalThis.fetch = async () => { throw new Error('network disabled'); };

function leaseBackupPath() {
  return path.join(dataDir, '.wechatbridge-lease-backup.json');
}

function backupLeaseLimits(cfg) {
  try {
    const p = leaseBackupPath();
    if (fs.existsSync(p)) return;
    const payload = {
      writerLeaseMaxTurns: cfg?.writerLeaseMaxTurns,
      plannerLeaseMaxTurns: cfg?.plannerLeaseMaxTurns,
    };
    fs.mkdirSync(path.dirname(p), { recursive: true });
    const tmp = `${p}.${process.pid}.${Date.now()}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(payload), 'utf8');
    fs.renameSync(tmp, p);
  } catch (err) {
    console.error('[tavern-bridge-cli] lease backup skipped:', err instanceof Error ? err.message : String(err));
  }
}

function consumeLeaseBackup() {
  try {
    const p = leaseBackupPath();
    if (!fs.existsSync(p)) return {};
    const saved = JSON.parse(fs.readFileSync(p, 'utf8'));
    try { fs.unlinkSync(p); } catch {}
    const patch = {};
    if (typeof saved?.writerLeaseMaxTurns === 'number' && Number.isFinite(saved.writerLeaseMaxTurns)) {
      patch.writerLeaseMaxTurns = saved.writerLeaseMaxTurns;
    }
    if (typeof saved?.plannerLeaseMaxTurns === 'number' && Number.isFinite(saved.plannerLeaseMaxTurns)) {
      patch.plannerLeaseMaxTurns = saved.plannerLeaseMaxTurns;
    }
    return patch;
  } catch (err) {
    console.error('[tavern-bridge-cli] lease restore skipped:', err instanceof Error ? err.message : String(err));
    return {};
  }
}

function options() {
  const out = {};
  const allowed = new Set(['--file', '--name', '--kind', '--text', '--story-key', '--before-count', '--before-turn-id']);
  for (let i = 0; i < argv.length; i++) {
    const key = argv[i];
    if (key === '--first-agy-turn') out[key] = true;
    else if (allowed.has(key) && i + 1 < argv.length) out[key] = argv[++i];
    else throw new Error('invalid arguments');
  }
  return out;
}

function validCardJson(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return false;
  const wrapped = raw.spec === 'chara_card_v2' || raw.spec === 'chara_card_v3';
  const data = wrapped ? raw.data : raw;
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  const named = typeof data.name === 'string' && data.name.trim().length > 0;
  const fields = ['first_mes', 'firstMessage', 'description', 'personality', 'scenario', 'system_prompt', 'character_book'];
  return named && fields.some(key => {
    const value = data[key];
    return typeof value === 'string' ? value.trim().length > 0 :
      key === 'character_book' && value && typeof value === 'object' && !Array.isArray(value);
  });
}

function pngMetadata(bytes) {
  let offset = 8;
  let chara = null;
  let ccv3 = null;
  while (offset + 12 <= bytes.length) {
    const size = bytes.readUInt32BE(offset);
    const end = offset + 8 + size;
    if (end + 4 > bytes.length) throw new Error('invalid PNG chunk');
    if (bytes.toString('ascii', offset + 4, offset + 8) === 'tEXt') {
      const chunk = bytes.subarray(offset + 8, end);
      const nul = chunk.indexOf(0);
      const keyword = chunk.toString('latin1', 0, nul).toLowerCase();
      if (nul > 0 && (keyword === 'chara' || keyword === 'ccv3')) {
        const raw = chunk.toString('latin1', nul + 1);
        if (keyword === 'ccv3') ccv3 = raw;
        else chara = raw;
      }
    }
    offset = end + 4;
  }
  const selected = ccv3 ?? chara;
  return selected === null ? null : JSON.parse(Buffer.from(selected, 'base64').toString('utf8'));
}

function scope(cfg, resolveStoryKey) {
  const slotId = cfg.activeChatSlots?.[cfg.activeCardId] || 'default';
  return { slotId, storyKey: resolveStoryKey(cfg.activeCardId || 'default', slotId) };
}

async function context() {
  const [{ TavernStorage }, { StoryLogStore, resolveStoryKey }, types, leases, handoff] = await Promise.all([
    load('core/storage'), load('core/story-log'), load('core/types'),
    load('core/writer-lease'), load('core/story-turn-handoff'),
  ]);
  const storage = new TavernStorage(dataDir);
  const log = new StoryLogStore(dataDir);
  return { storage, log, resolveStoryKey, types, leases, handoff };
}

async function resetShared(ctx, { fork = false, sync = false } = {}) {
  const { storage, log, resolveStoryKey, leases, handoff, types } = ctx;
  const cfg = storage.getConfig();
  const card = cfg.activeCardId ? storage.getCard(cfg.activeCardId) : null;
  const { storyKey } = scope(cfg, resolveStoryKey);
  const turns = log.readTurns(storyKey);
  const shared = storage.getSession('default');
  leases.clearAllLeases(shared);
  handoff.clearTurnHandoff(shared);
  handoff.clearPlotHandoff(shared);
  // The old root conversation is about to be discarded (card/slot/off/fresh).
  shared.activeRpConversationId = undefined;
  if (sync && card) {
    const mvu = await load('core/mvu-engine');
    const statTurn = [...turns].reverse().find(t => t.statData && (t.statDataReplaced || Object.keys(t.statData).length));
    const latest = turns.at(-1);
    const greetings = [card.firstMessage, ...(card.alternateGreetings || [])];
    const rawIdx = cfg.activeGreetingIndices?.[storyKey] ?? 0;
    const greetingIndex = Number.isInteger(rawIdx) ? Math.max(0, Math.min(greetings.length - 1, rawIdx)) : 0;
    const greeting = greetings[greetingIndex] || '';
    const books = [...(card.embeddedLorebook ? [card.embeddedLorebook] : []),
      ...(cfg.activeLorebookIds || []).map(id => storage.getLorebook(id)).filter(Boolean)];
    const fromBooks = mvu.extractInitVarFromLorebooks(books, cfg.userName || 'User', card.name) || {};
    const fromText = mvu.extractInitVarFromText(greeting, cfg.userName || 'User', card.name) || {};
    const base = mvu.mergeInitVarDefaults(fromBooks, fromText);
    shared.statData = statTurn?.statData || (
      greeting && /<update(?:variable)?>/i.test(greeting)
        ? mvu.applyMvuUpdates(base, greeting, { userName: cfg.userName || 'User', charName: card.name }).statData
        : base
    );
    shared.state = { ...types.createDefaultState(), ...(latest?.statsSnapshot || {}) };
    shared.turnCount = turns.length;
    shared.latestOptions = latest?.options || [];
  }
  storage.saveSession(shared);
  if (fork && card) storage.setPendingFork({ cardId: card.id, turns,
    state: shared.state, statData: shared.statData, createdAt: new Date().toISOString() });
  return { cfg, card, shared, turns, ...scope(cfg, resolveStoryKey) };
}

async function readStatus() {
  // Both constructors mkdir; avoid them on the read-only status path.
  if (!fs.existsSync(dataDir)) return { ok: true, activeCardId: null, activeCardName: '', slotId: 'default', turnCount: 0, cardCount: 0, outputMode: 'clean' };
  const { TavernStorage } = await load('core/storage');
  const { resolveStoryKey } = await load('core/story-log');
  const storage = new TavernStorage(dataDir);
  const cfg = storage.getConfig();
  const card = cfg.activeCardId ? storage.getCard(cfg.activeCardId) : null;
  const { slotId, storyKey } = scope(cfg, resolveStoryKey);
  const file = path.join(dataDir, 'stories', `${storyKey.replace(/[^a-zA-Z0-9_\-\u4e00-\u9fa5]/g, '_')}.jsonl`);
  const count = fs.existsSync(file) ? fs.readFileSync(file, 'utf8').split(/\r?\n/).filter(l => l.trim()).length : 0;
  return { ok: true, activeCardId: card?.id || null, activeCardName: card?.name || '', slotId,
    turnCount: count, cardCount: storage.listCards().length,
    outputMode: cfg.imBridge?.outputFormat?.mode || 'clean' };
}

async function importJsonAsset(ctx, raw, fallbackName) {
  const regexParser = await load('core/regex-parser');
  if (regexParser.isRegexImportJson(raw)) {
    let scripts;
    try { scripts = regexParser.parseRegexImportJson(raw); }
    catch (err) {
      console.error('[tavern-bridge-cli] invalid regex json:', err instanceof Error ? err.message : String(err));
      return { ...fail('INVALID_REGEX'), message: '正则脚本格式无效，未导入任何脚本。' };
    }
    if (!Array.isArray(scripts) || !scripts.length) return { ...fail('INVALID_REGEX'), message: '正则脚本为空，未导入任何脚本。' };
    const merged = [...ctx.storage.getGlobalRegexScripts()];
    for (const script of scripts) {
      const index = merged.findIndex(existing =>
        (script.id && existing.id === script.id) || (script.scriptName && existing.scriptName === script.scriptName));
      if (index < 0) merged.push(script);
      else merged[index] = script;
    }
    ctx.storage.saveGlobalRegexScripts(merged);
    await resetShared(ctx, { sync: true, fork: true });
    return { ok: true, assetType: 'regex', importedCount: scripts.length, totalCount: merged.length,
      names: scripts.map(script => script.scriptName) };
  }
  // null hands a valid card back to the unchanged card activation path.
  if (validCardJson(raw)) return null;
  const object = raw && typeof raw === 'object' && !Array.isArray(raw);
  if (object && Array.isArray(raw.prompts) &&
      (raw.prompts.length > 0 || Object.prototype.hasOwnProperty.call(raw, 'prompt_order'))) {
    const { parsePresetJson } = await load('core/preset-parser');
    let preset;
    try { preset = parsePresetJson(raw, { name: fallbackName }); }
    catch (err) {
      console.error('[tavern-bridge-cli] invalid preset json:', err instanceof Error ? err.message : String(err));
      return { ...fail('INVALID_PRESET'), message: '预设 JSON 格式无效，请发送有效的 SillyTavern 预设文件。' };
    }
    ctx.storage.savePreset(preset);
    ctx.storage.saveConfig({ activePresetId: preset.id });
    await resetShared(ctx, { sync: true, fork: true });
    return { ok: true, assetType: 'preset', presetId: preset.id, presetName: preset.name,
      promptCount: preset.prompts?.length || 0 };
  }
  const entries = object && raw.entries;
  if (entries && typeof entries === 'object' && Object.values(entries).some(entry =>
    entry && typeof entry === 'object' && !Array.isArray(entry) &&
      ['content', 'key', 'keys', 'comment', 'uid'].some(key => Object.prototype.hasOwnProperty.call(entry, key)))) {
    const { parseLorebookJson } = await load('core/lorebook-engine');
    let book;
    try { book = parseLorebookJson(raw, fallbackName); }
    catch (err) {
      console.error('[tavern-bridge-cli] invalid lorebook json:', err instanceof Error ? err.message : String(err));
      return { ...fail('INVALID_LOREBOOK'), message: '世界书 JSON 格式无效，请发送有效的 SillyTavern 世界书文件。' };
    }
    ctx.storage.saveLorebook(book);
    const ids = ctx.storage.getConfig().activeLorebookIds || [];
    const activeLorebookIds = ids.includes(book.id) ? ids : [...ids, book.id];
    ctx.storage.saveConfig({ activeLorebookIds });
    await resetShared(ctx, { sync: true, fork: true });
    return { ok: true, assetType: 'lorebook', lorebookId: book.id, lorebookName: book.name,
      entryCount: book.entries?.length || 0, activeCount: activeLorebookIds.length };
  }
  return { ...fail('UNSUPPORTED_JSON'),
    message: '未能识别为角色卡、预设、世界书或正则脚本，暂不支持导入第三方 ST 插件配置。' };
}

async function importCard(ctx, opts) {
  if (!['file', 'image'].includes(opts['--kind']) || !opts['--file']) return fail('INVALID_CARD');
  const bytes = fs.readFileSync(opts['--file']);
  const isPng = bytes.length >= 8 && bytes.subarray(0, 8).equals(pngSignature);
  const kind = opts['--kind'];
  if (kind === 'image' && !isPng) return fail('WECHAT_IMAGE_COMPRESSED');
  const parser = await load('core/card-parser');
  const fallbackName = path.basename(opts['--name'] || opts['--file']).replace(/\.[^.]+$/, '');
  let card;
  if (isPng) {
    let raw;
    try { raw = pngMetadata(bytes); } catch { return fail('INVALID_CARD'); }
    if (raw === null) return fail(kind === 'image' ? 'WECHAT_PNG_STRIPPED' : 'PNG_NO_CARD_METADATA');
    if (!validCardJson(raw)) return fail('INVALID_CARD');
    try { card = parser.parseCharacterCardPng(bytes, fallbackName); } catch { return fail('INVALID_CARD'); }
  } else if (path.extname(opts['--name'] || opts['--file']).toLowerCase() === '.json') {
    let raw;
    try { raw = JSON.parse(bytes.toString('utf8').replace(/^\uFEFF/, '')); } catch { return fail('INVALID_JSON'); }
    const asset = await importJsonAsset(ctx, raw, fallbackName);
    if (asset) return asset;
    try { card = parser.parseCharacterCardJson(raw, { fallbackName }); } catch { return fail('INVALID_CARD'); }
  } else return fail('INVALID_CARD');
  if (!card || !card.id || !card.name) return fail('INVALID_CARD');
  const hadSameName = ctx.storage.listCards().some(c => c.name === card.name);
  backupLeaseLimits(ctx.storage.getConfig());
  ctx.storage.saveCard(card);
  ctx.storage.saveConfig({ enabled: true, activeCardId: card.id, writerLeaseMaxTurns: 1, plannerLeaseMaxTurns: 1 });
  await resetShared(ctx, { sync: true, fork: true });
  const formatter = await load('core/im-formatter');
  const greetingPreview = formatter.stripCustomXmlTags(formatter.stripHtmlWidgetsFromText(card.firstMessage || '')).slice(0, 500);
  return { ok: true, assetType: 'card', cardId: card.id, cardName: card.name, hadSameName,
    loreCount: card.embeddedLorebook?.entries?.length || 0, regexCount: card.regexScripts?.length || 0,
    altGreetingCount: card.alternateGreetings?.length || 0, greetingPreview };
}

function selectAsset(items, selector) {
  if (/^\d+$/.test(selector)) return items[Number(selector) - 1] || null;
  const matches = items.filter(item => item.name.toLowerCase().includes(selector.toLowerCase()));
  return matches.length === 1 ? matches[0] : null;
}

async function assetSlash(ctx, text) {
  const [command, ...args] = text.trim().split(/\s+/);
  const cmd = (command || '').toLowerCase();
  if (!['/presets', '/preset', '/lorebooks', '/lorebook', '/regex'].includes(cmd)) return null;
  const reply = replyText => ({ ok: true, handled: true, replyText, resetAgySession: false });
  const cfg = ctx.storage.getConfig();
  if (cmd === '/regex') {
    const scripts = ctx.storage.getGlobalRegexScripts();
    const names = scripts.slice(0, 20).map((s, i) => `${i + 1}. ${(s.scriptName || '未命名').slice(0, 80)}`);
    return reply(`全局正则脚本：${scripts.length} 个\n${names.join('\n') || '暂无全局正则脚本，直接发送正则 JSON 文件即可导入。'}` +
      (scripts.length > 20 ? `\n另有 ${scripts.length - 20} 个脚本未展示。` : ''));
  }
  const preset = cmd === '/presets' || cmd === '/preset';
  const items = preset ? ctx.storage.listPresets() : ctx.storage.listLorebooks();
  const activeIds = cfg.activeLorebookIds || [];
  const label = preset ? '预设' : '外部世界书';
  if (cmd === '/presets' || cmd === '/lorebooks') {
    const lines = items.map((item, i) => `${i + 1}. ${item.name}` +
      (preset ? '' : ` · ${item.entries?.length || 0} 条词条`) +
      ((preset ? cfg.activePresetId === item.id : activeIds.includes(item.id)) ? ' ✅' : ''));
    return reply(`${label}：${items.length} 个\n${lines.join('\n') || `暂无${label}，直接发送 JSON 文件即可导入。`}\n` +
      (preset ? '/preset <序号|名称关键词|off> 切换预设' : '/lorebook <序号|名称关键词|off> 切换启用/停用'));
  }
  const selector = args.join(' ').trim();
  if (!selector) return reply(`用法：${cmd} <序号|名称关键词|off>`);
  let replyText;
  if (['off', 'none', 'clear'].includes(selector.toLowerCase())) {
    ctx.storage.saveConfig(preset ? { activePresetId: null } : { activeLorebookIds: [] });
    replyText = preset ? '已关闭当前预设。' : '已关闭全部外部世界书。';
  } else {
    const item = selectAsset(items, selector);
    if (!item) return reply(`未找到唯一匹配的${label}，请用列表中的序号或更完整的名称。`);
    if (preset) {
      ctx.storage.saveConfig({ activePresetId: item.id });
      replyText = `已激活预设：${item.name}`;
    } else {
      const enabled = activeIds.includes(item.id);
      ctx.storage.saveConfig({ activeLorebookIds: enabled ? activeIds.filter(id => id !== item.id) : [...activeIds, item.id] });
      replyText = `已${enabled ? '停用' : '启用'}外部世界书：${item.name}`;
    }
  }
  await resetShared(ctx, { sync: true, fork: true });
  return { ...reply(replyText), resetAgySession: true };
}

async function slash(ctx, text) {
  const local = await assetSlash(ctx, text);
  if (local) return local;
  const before = ctx.storage.getConfig();
  const slashCmd = text.trim().split(/\s+/)[0].toLowerCase().replace(/@[^\s]+$/, '');
  const beforeRollbackCount = slashCmd === '/rollback'
    ? ctx.log.readTurns(scope(before, ctx.resolveStoryKey).storyKey).length
    : null;
  const captured = [];
  let runtime = {};
  const proxy = new Proxy(ctx.storage, {
    get(target, key) {
      if (key === 'getImSecrets') return () => ({ telegramBotToken: 'local-capture-only' });
      if (key === 'getConfig') return () => {
        const cfg = target.getConfig();
        const imBridge = cfg?.imBridge && typeof cfg.imBridge === 'object' ? cfg.imBridge : {};
        const telegram = imBridge.telegram && typeof imBridge.telegram === 'object' ? imBridge.telegram : {};
        return {
          ...cfg,
          imBridge: {
            ...imBridge,
            enabled: true,
            provider: 'telegram',
            telegram: { ...telegram, apiBaseUrl: 'https://api.telegram.org' },
          },
        };
      };
      if (key === 'getImRuntime') return () => runtime;
      if (key === 'updateImRuntime') return updater => (runtime = updater(runtime));
      if (key === 'saveConfig') return patch => {
        if (!patch || typeof patch !== 'object' || !patch.imBridge ||
            typeof patch.imBridge !== 'object' || Array.isArray(patch.imBridge)) {
          return target.saveConfig(patch);
        }
        const original = target.getConfig();
        const originalBridge = original?.imBridge && typeof original.imBridge === 'object'
          ? original.imBridge : {};
        const merged = { ...originalBridge, ...patch.imBridge };
        for (const field of ['enabled', 'provider', 'telegram']) {
          if (Object.prototype.hasOwnProperty.call(originalBridge, field)) merged[field] = originalBridge[field];
          else delete merged[field];
        }
        return target.saveConfig({ ...patch, imBridge: merged });
      };
      const value = Reflect.get(target, key);
      return typeof value === 'function' ? value.bind(target) : value;
    },
  });
  const captureFetch = async (_url, init) => {
    const body = JSON.parse(init?.body || '{}');
    if (typeof body.text === 'string') captured.push(body.text);
    return { ok: true, status: 200, json: async () => ({ ok: true, result: { message_id: captured.length } }) };
  };
  const { tryHandleImSlashCommand } = await load('agy/im-commands');
  const handled = await tryHandleImSlashCommand(proxy, {
    provider: 'telegram', chatId: 'wechat-local', text, receivedAt: new Date().toISOString(), id: 'wechat-local',
  }, captureFetch);
  const after = ctx.storage.getConfig();
  const rolledBack = slashCmd === '/rollback' && beforeRollbackCount !== null &&
    ctx.log.readTurns(scope(after, ctx.resolveStoryKey).storyKey).length < beforeRollbackCount;
  const resetAgySession = handled && (before.activeCardId !== after.activeCardId ||
    JSON.stringify(before.activeChatSlots || {}) !== JSON.stringify(after.activeChatSlots || {}) ||
    rolledBack);
  if (resetAgySession) await resetShared(ctx, { sync: true, fork: true });
  return { ok: true, handled, replyText: captured.join('\n\n'), resetAgySession };
}

async function main() {
  if (!root || !dataDir) return fail('CONFIG_ERROR');
  const opts = options();
  if (command === 'status') return readStatus();
  const ctx = await context();
  if (command === 'rp-on') {
    backupLeaseLimits(ctx.storage.getConfig());
    ctx.storage.saveConfig({ enabled: true, writerLeaseMaxTurns: 1, plannerLeaseMaxTurns: 1 });
    await resetShared(ctx, { sync: true, fork: true });
    return readStatus();
  }
  if (command === 'rp-off') {
    await resetShared(ctx);
    ctx.storage.consumePendingFork();
    const restored = consumeLeaseBackup();
    ctx.storage.saveConfig({ ...restored, enabled: false });
    return { ok: true };
  }
  if (command === 'import-card') return importCard(ctx, opts);
  if (command === 'slash') return slash(ctx, opts['--text'] || '');
  if (command === 'pre-turn') {
    const cfg = ctx.storage.getConfig();
    if (!cfg.activeCardId || !ctx.storage.getCard(cfg.activeCardId)) return { ...fail('NO_ACTIVE_CARD'), cardCount: ctx.storage.listCards().length };
    backupLeaseLimits(cfg);
    ctx.storage.saveConfig({ writerLeaseMaxTurns: 1, plannerLeaseMaxTurns: 1 });
    const shared = ctx.storage.getSession('default');
    ctx.leases.clearAllLeases(shared);
    ctx.storage.saveSession(shared);
    const state = opts['--first-agy-turn'] ? await resetShared(ctx, { sync: true, fork: true }) :
      { card: ctx.storage.getCard(cfg.activeCardId), turns: ctx.log.readTurns(scope(cfg, ctx.resolveStoryKey).storyKey), ...scope(cfg, ctx.resolveStoryKey) };
    return { ok: true, storyKey: state.storyKey, slotId: state.slotId, cardName: state.card.name,
      beforeCount: state.turns.length, beforeLastTurnId: state.turns.at(-1)?.turnId || '' };
  }
  if (command === 'post-turn') {
    const count = Number(opts['--before-count']);
    if (!Number.isInteger(count) || count < 0 || !opts['--story-key']) return fail('INVALID_ARGUMENT');
    const turns = ctx.log.readTurns(opts['--story-key']);
    const prior = opts['--before-turn-id'];
    const previousIndex = prior ? turns.findIndex(t => t.turnId === prior) : -1;
    const added = turns.slice(previousIndex >= 0 ? previousIndex + 1 : count);
    const cfg = ctx.storage.getConfig();
    const card = cfg.activeCardId ? ctx.storage.getCard(cfg.activeCardId) : null;
    const { formatImTurnOutput } = await load('core/im-formatter');
    const formattedText = added.map(turn => formatImTurnOutput({ turn, charName: card?.name,
      userName: cfg.userName, format: cfg.imBridge?.outputFormat }).text).filter(Boolean).join('\n\n');
    return { ok: true, hasNewTurn: added.length > 0, floorIndex: added.at(-1)?.index || 0, formattedText };
  }
  return fail('UNKNOWN_COMMAND');
}

try {
  writeStdout(JSON.stringify(await main()));
} catch (err) {
  const detail = err instanceof Error ? (err.stack || err.message) : String(err);
  console.error(`[tavern-bridge-cli] ${command || 'unknown'}: ${detail}`);
  writeStdout(JSON.stringify(fail('BRIDGE_ERROR')));
}
