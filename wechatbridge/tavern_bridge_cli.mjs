#!/usr/bin/env node
// Local JSON protocol. Tavern supplies the parser/storage/formatter; no network here.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { pathToFileURL } from 'node:url';
import { types } from 'node:util';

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

const FULL_HTML_DOC_RE = /<!doctype\s+html[\s\S]*?<\/html>/gi;
const HTML_COMMENT_RE = /<!--[\s\S]*?-->/g;
const STYLE_OR_SCRIPT_RE = /<(style|script)\b[^>]*>[\s\S]*?<\/\1>/gi;
const DETAILS_BLOCK_RE = /<details\b[^>]*>[\s\S]*?<\/details>/gi;
const UPDATE_BLOCK_RE = /<update(?:variable)?>[\s\S]*?<\/update(?:variable)?>/gi;
const STATUS_TAG_RE = /<(status(?:[_-]?bar)?)\b[^>]*>([\s\S]*?)<\/status(?:[_-]?bar)?\s*>/gi;
const UNCLOSED_STATUS_TAIL_RE = /<(status(?:[_-]?bar)?)\b[^>]*>([\s\S]*)$/i;
const ORPHAN_STATUS_CLOSE_RE = /<\/status(?:[_-]?bar)?\s*>/gi;
const STATUS_PLACEHOLDER_TAG_RE = /<StatusPlaceHolderImpl\b[^>]*>[\s\S]*?<\/StatusPlaceHolderImpl>|<StatusPlaceHolderImpl\b[^>]*\/?>/gi;
const BARE_STATUS_PIPE_TAG_SOURCE = '\\{(?:[a-z][a-z0-9_]{1,24}_(?:info|status|state|bar|list|data))\\|';
const BARE_STATUS_PIPE_START_RE = new RegExp(BARE_STATUS_PIPE_TAG_SOURCE, 'i');
const HTML_STATUS_CONTAINER_FAST_RE = /<(?:div|section|aside|table|article|header|footer|fieldset|nav)\b/i;
const HTML_STATUS_CONTAINER_TOKEN_RE = /<(\/?)(div|section|aside|table|article|header|footer|fieldset|nav)\b([^>]*)>/gi;
const HTML_STATUS_ATTR_PAIR_RE = /(?<=^|[\s"'`;])(?:class|id|name|role|aria-label|data-[a-zA-Z0-9_-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/gi;
const HTML_STATUS_TITLE_RE = /(?:角色|人物|当前|实时|完整|个人|冒险者|主角|回合|世界|队伍)?\s*状态(?:栏|速览|面板|卡片|信息|概览|汇总)|\bstatus\s*(?:bar|panel|card|overview|summary|board)\b/i;
const HTML_STATUS_FIELD_KEY_RE = /(?:时间|时辰|日期|地点|位置|当前位置|区域|身份|职业|等级|境界|冒险家等级|生命|生命值|体力|精力|耐力|魔力|法力|理智|精神|好感|好感度|关系|装备|外衫|内衬|内衣|服装|衣着|重要物品|道具|背包|技能|习得技能|身体状态|特殊状态|状态|近况|契约|任务|当前任务|主线|目标|金钱|金币|财富|负债|人物心声|心声|评语|评价|备注|\bhp|\bmp|\bsp|\blv|\blevel|\bgold|\blocation|\btime|\bmood|\boutfit|\baffection)\s*[：:|｜]/gi;
const RESIDUAL_HTML_BLOCK_CLOSE_RE = /<\/(?:p|div|li|tr|h[1-6]|blockquote|section|article|header|footer|aside|table|fieldset|legend|nav)>/gi;
const RESIDUAL_KNOWN_HTML_TAG_RE = /<\/?(?:p|div|span|a|img|table|thead|tbody|tr|td|th|ul|ol|li|h[1-6]|blockquote|section|article|header|footer|aside|main|nav|fieldset|legend|dl|dt|dd|figure|figcaption|button|input|label|form|svg|path|iframe|hr|strong|em|b|i|u|s|del|code|pre|font|center|small|big|sub|sup)\b[^>]*\/?>/gi;
const OPTION_TAG_RE = /<(wave_options|options?|choices?|actions?|branches?|suggestions?|action_options|next_actions|choice_list|user_options|player_options|story_options|prompt_options)\b[^>]*>([\s\S]*?)<\/\1>/gi;
const UNCLOSED_OPTION_TAIL_RE = /<(wave_options|options?|choices?|actions?|branches?|suggestions?|action_options|next_actions|choice_list|user_options|player_options|story_options|prompt_options)\b[^>]*>([\s\S]+)$/i;
const WECHAT_RP_LAYOUT_GUIDE = [
  '[微信端排版提示｜方案A轻小说/剧本分层风（最高优先级输出约束）]',
  '- 篇幅硬约束（最高优先级）：单轮剧情正文严格控制在 500 字左右（400~600 字）！聚焦当前动作与即时反应，推进一小步即停在玩家决策点，禁止水字数或跨阶段推进（若预设、世界书或角色卡中有 1000 字以上字数要求，一律以本条 500 字约束为准！）。',
  '- 禁输出状态栏（最高优先级）：不要输出 <status>...</status>、<status_bar>...</status_bar> 或任何状态栏块（仅保留剧情正文与末尾 <options> 3 个简短可选行动）。',
  '- 视觉分层：',
  '  1. 场景/时间切镜顶行用胶囊：▸ `时间 · 地点`，后空一行再接正文。',
  '  2. 动作与对话（主线黑字）：短段化（每段 ≤ 4 行 / ~100 字），人物对话尽量独立成段；仅核心动作爆点或情绪转折用 **加粗**（每段最多 1~2 处，避免中文全角标点紧贴 ** 或 * 导致无法闭合），低语/轻声可偶用 *斜体*；道具/招式/关键数值变动用 `胶囊`。',
  '  3. 环境氛围、内心独白与旁白（降噪灰字层）：放入 `> ` 引用块。',
  '  4. 场景或节奏大转折用 `---` 分幕。',
  '- 严格约束：严禁使用 #/##/### 标题语法、禁用 Markdown 表格、禁用 HTML 标签、引用块内不嵌围栏代码块；完整保留角色卡人设与原有文风。',
  '- 行动选项：每轮剧情正文之后，务必在末尾附带一个 <options>...</options> 块，给出 3 个不同方向的简短具体可选行动（每条 ≤ 28 字，格式 `1. [标签]：具体行动`，标签 2~4 字），供用户直接回复数字 1/2/3 或自由输入。',
  '- 排版示范：',
  '▸ `深秋清晨 · 橡木镇酒馆`',
  '> 炉火劈啪作响，松木与麦芽酒的暖意混在晨雾里，门外的霜还没化透。',
  '她推开木门，随手把 `半旧皮甲` 扣紧，目光**骤然停在**柜台后的黑匣上。',
  '“老板，这东西你从哪儿收来的？”',
  '> *看来昨晚那场风波，比预想中来得更快。*',
  '<options>',
  '1. [追问]：按住柜台逼问老板黑匣来历',
  '2. [试探]：装作闲聊套出卖家的去向',
  '3. [观察]：先退到角落留意酒馆里的生面孔',
  '</options>',
].join('\n');

const BREATHING_MIN_PARA_CHARS = 180;
const BREATHING_TARGET_CHARS = 140;
const BREATHING_MIN_NARRATIVE_CHUNK = 24;
const BREATHING_MIN_FALLBACK_CHUNK = 40;
const WECHAT_PRIMARY_BUBBLE_MAX_CHARS = 1900;
const PROTECTED_LINE_RE = /^\s*(?:>|```|(?:---+|\*\*\*+|___+)\s*$|[-*+•·]\s+|\d+[.)]\s+|#{1,6}\s+|▸\s+)/;
const SENTENCE_END_CHARS = new Set(['。', '！', '？', '!', '?']);
const QUOTE_END_INNER_CHARS = new Set(['。', '！', '？', '!', '?', '…']);
const BLOCKING_AFTER_QUOTE_CHARS = new Set(['，', '、', '；', '：', ',', ';', ':', '）', ')', '》', '】', '」', '』']);
const CLOSING_PUNCT_CHARS = new Set(['”', '’', '」', '』', '）', ')', '》', '】']);

const CM_PUNCT_RE = /[\p{P}\p{S}]/u;
const HTML_REAL_TAG_RE = /<\/?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^>]*)?\/?>/g;
const SCENE_HEADER_ONLY_RE = /^✦\s+\*\*.+\*\*(?:\s*·\s*`#\d+`)?$/;

function splitByFencedCode(input) {
  const text = String(input || '');
  if (!text) return [];
  const rawLines = text.split(/(?<=\n)/);
  const chunks = [];
  let buf = '';
  let inFence = false;
  let fenceChar = '';
  let fenceLen = 0;

  const flush = isCode => {
    if (buf) {
      chunks.push({ isCode, text: buf });
      buf = '';
    }
  };

  for (const line of rawLines) {
    const bare = line.replace(/\r?\n$/, '');
    if (!inFence) {
      const open = /^[ \t]{0,3}(`{3,}|~{3,})(.*)$/.exec(bare);
      if (open && !(open[1][0] === '`' && open[2].includes('`'))) {
        flush(false);
        inFence = true;
        fenceChar = open[1][0];
        fenceLen = open[1].length;
        buf += line;
        continue;
      }
      // Also recognize a fenced block opening immediately after a block-level HTML tag (e.g. <hr>```html)
      const htmlFence = /^(.*?(?:<\/(?:blockquote|p|div|section|article|details)>|<(?:hr|br)\b[^>]*\/?>))[ \t]*(`{3,}|~{3,})([a-zA-Z0-9_+-]*)$/.exec(bare);
      if (htmlFence) {
        buf += htmlFence[1];
        flush(false);
        inFence = true;
        fenceChar = htmlFence[2][0];
        fenceLen = htmlFence[2].length;
        buf += line.slice(htmlFence[1].length);
        continue;
      }
      buf += line;
    } else {
      buf += line;
      const closeRe = fenceChar === '`'
        ? new RegExp(`^[ \\t]{0,3}\`{${fenceLen},}[ \\t]*$`)
        : new RegExp(`^[ \\t]{0,3}~{${fenceLen},}[ \\t]*$`);
      if (closeRe.test(bare)) {
        flush(true);
        inFence = false;
        fenceChar = '';
        fenceLen = 0;
      }
    }
  }
  flush(inFence);
  return chunks;
}

function mapOutsideFencedCode(input, fn, { preserveEdges = false } = {}) {
  return splitByFencedCode(input)
    .map(chunk => {
      if (chunk.isCode) return chunk.text;
      if (!preserveEdges) return fn(chunk.text);
      const lead = /^\s*/.exec(chunk.text)?.[0] || '';
      const trail = /\s*$/.exec(chunk.text)?.[0] || '';
      const core = chunk.text.trim();
      if (!core) return chunk.text;
      return `${lead}${fn(core)}${trail}`;
    })
    .join('');
}

function normalizeWhitespace(input) {
  return String(input || '')
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function stripHeadingHashes(text) {
  return mapOutsideFencedCode(text, seg =>
    seg.replace(/^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*#*$/gm, '**$1**')
  );
}

function quoteLines(text, heading = '') {
  // Never nest fenced code blocks inside WeChat blockquotes (breaks rendering),
  // but only strip line-leading fence delimiter lines so inline backticks never drop prose.
  const cleaned = normalizeWhitespace(
    String(text || '').replace(/^[ \t]*(?:`{3,}|~{3,})[^\n]*(?:\r?\n|$)/gm, '')
  );
  if (!cleaned && !heading) return '';
  const out = [];
  if (heading) {
    out.push(`> **${heading}**`);
    if (cleaned) out.push('>');
  }
  if (cleaned) {
    for (const line of cleaned.split('\n')) {
      out.push(line.trim() ? `> ${line}` : '>');
    }
  }
  return out.join('\n');
}

function isCmPunct(ch) {
  return Boolean(ch) && CM_PUNCT_RE.test(ch);
}

function isCmWordLike(ch) {
  return Boolean(ch) && !/\s/.test(ch) && !isCmPunct(ch);
}

function stripRedundantSameMarker(line, marker) {
  if (!marker) return line;
  const escaped = marker.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  if (marker === '*') {
    return line.replace(/(?<!\*)\*(?!\*)([^*\n]+?)(?<!\*)\*(?!\*)/g, '$1');
  }
  return line.replace(new RegExp(`${escaped}([^\\n]+?)${escaped}`, 'g'), '$1');
}

function wrapInlinePerLine(inner, marker, beforeChar = '', afterChar = '') {
  const cleaned = normalizeWhitespace(inner);
  if (!cleaned) return '';
  const lines = cleaned.split('\n');
  const wrapped = lines
    .map((line, idx) => {
      const trimmed = stripRedundantSameMarker(line.trim(), marker).trim();
      if (!trimmed) return '';
      const firstCh = [...trimmed][0] || '';
      const lastCh = [...trimmed].at(-1) || '';
      const leftPrev = idx === 0 ? beforeChar : '';
      const rightNext = idx === lines.length - 1 ? afterChar : '';
      const needLeftSpace = isCmWordLike(leftPrev) && isCmPunct(firstCh);
      const needRightSpace = isCmPunct(lastCh) && isCmWordLike(rightNext);
      return `${needLeftSpace ? ' ' : ''}${marker}${trimmed}${marker}${needRightSpace ? ' ' : ''}`;
    })
    .join('\n');
  return wrapped;
}

function replaceInnermostTag(text, tagGroup, replacer) {
  const re = new RegExp(`<(${tagGroup})\\b[^>]*>((?:(?!<\\/?\\1\\b)[\\s\\S])*?)<\\/\\1>`, 'gi');
  let out = text;
  for (let pass = 0; pass < 10; pass++) {
    let changed = false;
    out = out.replace(re, (full, tag, inner, offset, source) => {
      changed = true;
      const beforeChar = offset > 0 ? source[offset - 1] : '';
      const afterChar = offset + full.length < source.length ? source[offset + full.length] : '';
      return replacer(full, tag, inner, beforeChar, afterChar);
    });
    if (!changed) break;
  }
  return out;
}

function convertHtmlSegmentToMarkdown(segment) {
  let out = String(segment || '')
    .replace(FULL_HTML_DOC_RE, '')
    .replace(HTML_COMMENT_RE, '')
    .replace(STYLE_OR_SCRIPT_RE, '')
    .replace(DETAILS_BLOCK_RE, '');

  out = replaceInnermostTag(out, 'blockquote', (_full, _tag, inner) => {
    const converted = convertHtmlSegmentToMarkdown(inner);
    const quoted = quoteLines(converted);
    return quoted ? `\n\n${quoted}\n\n` : '';
  });

  out = out
    .replace(/<hr\b[^>]*\/?>/gi, '\n\n---\n\n')
    .replace(/<br\s*\/?>/gi, '\n');

  out = replaceInnermostTag(out, 'code', (_full, _tag, inner) => {
    const trimmed = String(inner || '').trim();
    if (!trimmed) return '';
    if (trimmed.includes('\n')) return trimmed;
    if (trimmed.includes('`')) return `\`\` ${trimmed} \`\``;
    return `\`${trimmed}\``;
  });
  out = replaceInnermostTag(out, 'em|i', (_full, _tag, inner, beforeChar, afterChar) =>
    wrapInlinePerLine(inner, '*', beforeChar, afterChar)
  );
  out = replaceInnermostTag(out, 'strong|b', (_full, _tag, inner, beforeChar, afterChar) =>
    wrapInlinePerLine(inner, '**', beforeChar, afterChar)
  );
  out = replaceInnermostTag(out, 's|del', (_full, _tag, inner, beforeChar, afterChar) =>
    wrapInlinePerLine(inner, '~~', beforeChar, afterChar)
  );

  return out;
}

function htmlEmphasisToMarkdown(rawText) {
  return mapOutsideFencedCode(rawText, convertHtmlSegmentToMarkdown);
}

function cleanProseForWeChat(text, formatter, { stripHtml = true, stripCustom = true } = {}) {
  let out = String(text || '');
  if (stripCustom) {
    out = stripStatusBlocksForWeChat(out, { stripHtml: false });
  }
  if (stripHtml) {
    out = mapOutsideFencedCode(out, seg => stripHtmlStatusWidgets(seg.replace(STATUS_PLACEHOLDER_TAG_RE, '')));
    out = htmlEmphasisToMarkdown(out);
    if (typeof formatter?.stripHtmlWidgetsFromText === 'function') {
      out = mapOutsideFencedCode(out, seg => formatter.stripHtmlWidgetsFromText(seg), { preserveEdges: true });
    }
    out = mapOutsideFencedCode(out, seg =>
      seg
        .replace(STATUS_PLACEHOLDER_TAG_RE, '')
        .replace(RESIDUAL_HTML_BLOCK_CLOSE_RE, '\n')
        .replace(RESIDUAL_KNOWN_HTML_TAG_RE, '')
        .replace(/&nbsp;/gi, ' ')
    );
  }
  if (stripCustom) {
    if (typeof formatter?.stripCustomXmlTags === 'function') {
      out = mapOutsideFencedCode(out, seg => formatter.stripCustomXmlTags(seg), { preserveEdges: true });
    }
    out = stripStatusBlocksForWeChat(out, { stripHtml: false });
  }
  return normalizeWhitespace(out);
}

function isProtectedBreathingBlock(block) {
  if (!block || block.length <= BREATHING_MIN_PARA_CHARS) return true;
  if (block.includes('```')) return true;
  for (const line of block.split('\n')) {
    if (PROTECTED_LINE_RE.test(line)) return true;
  }
  return false;
}

const QUOTE_PAIRS = new Map([
  ['“', '”'],
  ['「', '」'],
]);
const OPENING_QUOTES = new Set(['“', '「']);
const CLOSING_QUOTES = new Set(['”', '」']);

function hasCompleteChineseQuote(para) {
  return /“[^“”]{2,}”|「[^「」]{2,}」/.test(String(para || ''));
}

function isStandaloneQuoteSegment(seg) {
  const s = String(seg || '').trim();
  return /^(?:\*{1,2}|_{1,2})?(?:“[^“”]+”|「[^「」]+」)(?:\*{1,2}|_{1,2})?$/.test(s);
}

function hasClosingQuoteAhead(para, fromIdx, openCh, closeCh) {
  let depth = 1;
  for (let j = fromIdx; j < para.length; j++) {
    if (para[j] === openCh) depth++;
    else if (para[j] === closeCh) {
      depth--;
      if (depth === 0) return true;
    }
  }
  return false;
}

function computeProtectedInlineRanges(para) {
  const ranges = [];
  const codeRanges = [];

  // 1. Exact backtick inline code spans
  for (let i = 0; i < para.length; i++) {
    if (para[i] !== '`') continue;
    let run = 0;
    while (i + run < para.length && para[i + run] === '`') run++;
    let foundEnd = -1;
    for (let j = i + run; j < para.length; j++) {
      if (para[j] !== '`') continue;
      let closeRun = 0;
      while (j + closeRun < para.length && para[j + closeRun] === '`') closeRun++;
      if (closeRun === run) {
        foundEnd = j + closeRun;
        break;
      }
      j += closeRun - 1;
    }
    if (foundEnd !== -1) {
      codeRanges.push({ start: i, end: foundEnd });
      ranges.push({ start: i, end: foundEnd });
      i = foundEnd - 1;
    } else {
      i += run - 1;
    }
  }

  const inCode = idx => codeRanges.some(r => idx >= r.start && idx < r.end);

  // 2. Collect emphasis tokens (~~, **, __, *, _) outside inline code
  const tokens = [];
  for (let i = 0; i < para.length; i++) {
    if (inCode(i)) continue;
    const ch = para[i];
    if (ch !== '*' && ch !== '_' && ch !== '~') continue;
    if (ch === '~') {
      if (para[i + 1] === '~') {
        tokens.push({ marker: '~~', start: i, end: i + 2 });
        i += 1;
      }
      continue;
    }
    let run = 0;
    while (i + run < para.length && para[i + run] === ch && !inCode(i + run)) run++;
    // Decompose runs (e.g. *** -> ** and *) so nested bold+italic pairs cleanly
    let offset = i;
    let rem = run;
    while (rem >= 2) {
      tokens.push({ marker: ch + ch, start: offset, end: offset + 2 });
      offset += 2;
      rem -= 2;
    }
    if (rem === 1) {
      tokens.push({ marker: ch, start: offset, end: offset + 1 });
    }
    i += run - 1;
  }

  // 3. Pair valid opening/closing delimiters without phase inversion on orphan markers
  const stacks = new Map([
    ['~~', []],
    ['**', []],
    ['__', []],
    ['*', []],
    ['_', []],
  ]);

  const isAsciiWord = c => Boolean(c) && /[A-Za-z0-9]/.test(c);

  for (const tok of tokens) {
    const prev = tok.start > 0 ? para[tok.start - 1] : '';
    const next = tok.end < para.length ? para[tok.end] : '';
    const isUnder = tok.marker[0] === '_';
    const intraWordUnder = isUnder && isAsciiWord(prev) && isAsciiWord(next);
    if (intraWordUnder) continue;

    const canClose = Boolean(prev) && !/\s/.test(prev);
    const prevIsWordAndNextIsPunct = isCmWordLike(prev) && isCmPunct(next);
    const canOpen = Boolean(next) && !/\s/.test(next) && !prevIsWordAndNextIsPunct;

    const stack = stacks.get(tok.marker);
    if (canClose && stack.length > 0) {
      const openTok = stack.pop();
      if (tok.start > openTok.end) {
        ranges.push({ start: openTok.start, end: tok.end });
      }
    } else if (canOpen) {
      stack.push(tok);
    }
  }

  return ranges.sort((a, b) => a.start - b.start || b.end - a.end);
}

function findBreathingBreakpoints(para) {
  const map = new Map();
  const protectedRanges = computeProtectedInlineRanges(para);

  const isStrictlyInsideProtected = pos =>
    protectedRanges.some(r => pos > r.start && pos < r.end);

  const advancePastClosingProtected = idx => {
    let cur = idx;
    let progressed = true;
    while (progressed) {
      progressed = false;
      for (const r of protectedRanges) {
        if (cur > r.start && cur < r.end) {
          // If only closing delimiters remain before r.end, snap to r.end
          const tail = para.slice(cur, r.end);
          if (/^[*_~`]+$/.test(tail)) {
            cur = r.end;
            progressed = true;
          }
        }
      }
    }
    return cur;
  };

  const record = (pos, priority) => {
    if (pos <= 0 || pos >= para.length) return;
    if (!para.slice(pos).trim()) return;
    if (isStrictlyInsideProtected(pos)) return;
    const prev = map.get(pos) || 0;
    if (priority > prev) map.set(pos, priority);
  };

  let quoteStack = [];
  let parenDepth = 0;
  let lastQuoteInnerChar = '';

  for (let i = 0; i < para.length; i++) {
    const ch = para[i];
    if (isStrictlyInsideProtected(i)) continue;

    if (ch === '（' || ch === '(') {
      parenDepth++;
      continue;
    }
    if ((ch === '）' || ch === ')') && parenDepth > 0) {
      parenDepth--;
      continue;
    }
    if (OPENING_QUOTES.has(ch)) {
      const closeCh = QUOTE_PAIRS.get(ch);
      if (hasClosingQuoteAhead(para, i + 1, ch, closeCh)) {
        if (quoteStack.length === 0) lastQuoteInnerChar = '';
        quoteStack.push(closeCh);
      }
      continue;
    }
    if (CLOSING_QUOTES.has(ch)) {
      if (quoteStack.length > 0 && quoteStack.at(-1) === ch) {
        quoteStack.pop();
        if (quoteStack.length === 0 && parenDepth === 0) {
          let endPos = i + 1;
          let hasEndPunct = QUOTE_END_INNER_CHARS.has(lastQuoteInnerChar);
          while (endPos < para.length && (SENTENCE_END_CHARS.has(para[endPos]) || para[endPos] === '…')) {
            hasEndPunct = true;
            endPos++;
          }
          const afterPunct = endPos;
          endPos = advancePastClosingProtected(endPos);
          let look = endPos;
          while (look < para.length && (para[look] === ' ' || para[look] === '\t' || para[look] === '\n')) look++;
          const nextCh = para[look] || '';
          if (hasEndPunct && nextCh && !BLOCKING_AFTER_QUOTE_CHARS.has(nextCh) && !isStrictlyInsideProtected(endPos)) {
            record(endPos, 2);
          }
          i = Math.max(i, afterPunct - 1);
          if (endPos > afterPunct) i = endPos - 1;
        }
      }
      continue;
    }

    if (quoteStack.length > 0) {
      if (!/\s/.test(ch)) lastQuoteInnerChar = ch;
      continue;
    }
    if (parenDepth > 0) continue;

    const isEllipsisEnd = ch === '…' && para[i + 1] !== '…';
    if (SENTENCE_END_CHARS.has(ch) || isEllipsisEnd) {
      let endPos = i + 1;
      while (endPos < para.length && (SENTENCE_END_CHARS.has(para[endPos]) || para[endPos] === '…')) {
        endPos++;
      }
      if (endPos < para.length && CLOSING_PUNCT_CHARS.has(para[endPos])) {
        i = endPos - 1;
        continue;
      }
      const afterEnd = advancePastClosingProtected(endPos);
      if (!isStrictlyInsideProtected(afterEnd)) {
        let look = afterEnd;
        while (look < para.length && (para[look] === ' ' || para[look] === '\t' || para[look] === '\n')) look++;
        const startsQuote =
          OPENING_QUOTES.has(para[look]) ||
          ((para.slice(look, look + 2) === '**' || para.slice(look, look + 2) === '__') && OPENING_QUOTES.has(para[look + 2])) ||
          ((para[look] === '*' || para[look] === '_') && OPENING_QUOTES.has(para[look + 1]));
        if (startsQuote) {
          record(afterEnd, 2);
        } else if (SENTENCE_END_CHARS.has(ch)) {
          record(afterEnd, 1);
        }
      }
      i = afterEnd - 1;
    }
  }

  return [...map.entries()]
    .map(([pos, priority]) => ({ pos, priority }))
    .sort((a, b) => a.pos - b.pos);
}

function splitLongSegmentBySentence(seg) {
  if (seg.length <= BREATHING_MIN_PARA_CHARS) return [seg];
  const points = findBreathingBreakpoints(seg).map(p => p.pos);
  if (points.length === 0) return [seg];

  const out = [];
  let start = 0;
  while (seg.length - start > BREATHING_MIN_PARA_CHARS) {
    const minPos = start + BREATHING_MIN_FALLBACK_CHUNK;
    const maxPos = seg.length - BREATHING_MIN_FALLBACK_CHUNK;
    const target = start + BREATHING_TARGET_CHARS;
    let best = -1;
    let bestDist = Infinity;
    for (const pos of points) {
      if (pos < minPos || pos > maxPos) continue;
      const dist = Math.abs(pos - target);
      if (dist < bestDist) {
        bestDist = dist;
        best = pos;
      }
    }
    if (best < 0) break;
    const piece = seg.slice(start, best).trim();
    if (!piece) break;
    out.push(piece);
    start = best;
    while (start < seg.length && /\s/.test(seg[start])) start++;
  }
  const tail = seg.slice(start).trim();
  if (tail) out.push(tail);
  return out.length > 0 ? out : [seg];
}

function splitParagraphForBreathing(para) {
  if (isProtectedBreathingBlock(para)) return para;
  const hasQuote = hasCompleteChineseQuote(para);
  if (!hasQuote && para.length <= 260) return para;

  let segments = [];
  if (hasQuote) {
    const breakpoints = findBreathingBreakpoints(para);
    const quoteCuts = breakpoints.filter(b => b.priority === 2).map(b => b.pos);
    let start = 0;
    for (const pos of quoteCuts) {
      if (pos <= start) continue;
      const piece = para.slice(start, pos).trim();
      const rest = para.slice(pos).trim();
      const pieceOk = piece.length >= BREATHING_MIN_NARRATIVE_CHUNK || isStandaloneQuoteSegment(piece);
      const restOk = rest.length >= BREATHING_MIN_NARRATIVE_CHUNK || isStandaloneQuoteSegment(rest);
      if (piece && rest && pieceOk && restOk) {
        segments.push(piece);
        start = pos;
        while (start < para.length && /\s/.test(para[start])) start++;
      }
    }
    const tail = para.slice(start).trim();
    if (tail) segments.push(tail);
  }
  if (segments.length === 0) segments = [para];

  const finalSegments = [];
  for (const seg of segments) {
    finalSegments.push(...splitLongSegmentBySentence(seg));
  }
  const joined = finalSegments.join('\n\n');
  // Lossless guard: never alter, drop, or inject any non-whitespace character.
  if (joined.replace(/\s+/g, '') !== para.replace(/\s+/g, '')) {
    return para;
  }
  return joined;
}

function enhanceNarrativeBreathing(text) {
  const input = String(text || '');
  if (!input.trim()) return input;
  const processed = mapOutsideFencedCode(input, part => {
    const blocks = part.replace(/\r\n?/g, '\n').split(/\n{2,}/);
    return blocks
      .map(block => {
        const nlIdx = block.indexOf('\n');
        if (nlIdx > 0) {
          const firstLine = block.slice(0, nlIdx);
          const rest = block.slice(nlIdx + 1);
          if (/^\s*▸\s+/.test(firstLine) && rest.trim()) {
            return `${firstLine}\n\n${splitParagraphForBreathing(rest)}`;
          }
        }
        return splitParagraphForBreathing(block);
      })
      .join('\n\n');
  });
  if (processed.replace(/\s+/g, '') !== input.replace(/\s+/g, '')) {
    return input;
  }
  return processed;
}

function splitBySceneDividersOutsideFences(text) {
  const chunks = splitByFencedCode(text);
  const scenes = [];
  let current = '';
  for (const chunk of chunks) {
    if (chunk.isCode) {
      current += chunk.text;
      continue;
    }
    const subParts = chunk.text.split(/(?:^|\n)[ \t]*---[ \t]*(?:\n|$)/);
    for (let j = 0; j < subParts.length; j++) {
      if (j > 0) {
        const cleaned = normalizeWhitespace(current);
        if (cleaned) scenes.push(cleaned);
        current = '';
      }
      current += subParts[j];
    }
  }
  const tail = normalizeWhitespace(current);
  if (tail) scenes.push(tail);
  return scenes;
}

function splitOversizedParagraph(para, maxLen) {
  if (para.length <= maxLen) return [para];
  const out = [];
  let remaining = para;
  while (remaining.length > maxLen) {
    let cut = -1;
    // Prefer newline boundary, then Chinese/ASCII sentence boundary
    const searchWindow = remaining.slice(0, maxLen);
    const nl = searchWindow.lastIndexOf('\n');
    if (nl >= Math.floor(maxLen * 0.4)) {
      cut = nl;
    } else {
      for (let i = maxLen - 1; i >= Math.floor(maxLen * 0.4); i--) {
        if (SENTENCE_END_CHARS.has(remaining[i])) {
          let end = i + 1;
          while (end < remaining.length && CLOSING_PUNCT_CHARS.has(remaining[end]) && end <= maxLen) end++;
          cut = end;
          break;
        }
      }
    }
    if (cut <= 0) cut = maxLen;
    const piece = remaining.slice(0, cut).trim();
    if (piece) out.push(piece);
    remaining = remaining.slice(cut).trim();
  }
  if (remaining) out.push(remaining);
  return out.length > 0 ? out : [para];
}

function splitOversizedSceneByParagraph(scene, maxLen) {
  if (scene.length <= maxLen) return [scene];
  // Split into paragraph units while keeping fenced code blocks atomic
  const chunks = splitByFencedCode(scene);
  const units = [];
  for (const chunk of chunks) {
    if (chunk.isCode) {
      const trimmed = chunk.text.trim();
      if (trimmed) units.push(trimmed);
    } else {
      for (const p of chunk.text.split(/\n{2,}/)) {
        const trimmed = p.trim();
        if (trimmed) units.push(trimmed);
      }
    }
  }
  const bubbles = [];
  let current = '';
  for (const unit of units) {
    const pieces = unit.length > maxLen && !/^[ \t]{0,3}(?:`{3,}|~{3,})/.test(unit)
      ? splitOversizedParagraph(unit, maxLen)
      : [unit];
    for (const piece of pieces) {
      if (!current) {
        current = piece;
        continue;
      }
      const merged = `${current}\n\n${piece}`;
      if (merged.length <= maxLen) {
        current = merged;
      } else {
        bubbles.push(current);
        current = piece;
      }
    }
  }
  if (current) bubbles.push(current);
  return bubbles.length > 0 ? bubbles : [scene];
}

function splitPrimaryBubblesByScene(primaryText, maxLen = WECHAT_PRIMARY_BUBBLE_MAX_CHARS) {
  const text = normalizeWhitespace(primaryText);
  if (!text) return [];
  if (text.length <= maxLen) return [text];

  const scenes = splitBySceneDividersOutsideFences(text);
  // Never isolate a standalone floor header into its own empty bubble
  if (scenes.length >= 2 && SCENE_HEADER_ONLY_RE.test(scenes[0].trim())) {
    const header = scenes.shift();
    scenes[0] = `${header}\n\n${scenes[0]}`;
  }

  const normalizedScenes = scenes.length > 0 ? scenes : [text];
  const bubbles = [];
  let current = '';

  const flushCurrent = () => {
    if (!current) return;
    bubbles.push(...splitOversizedSceneByParagraph(current, maxLen));
    current = '';
  };

  for (const scene of normalizedScenes) {
    if (!current) {
      if (scene.length > maxLen) {
        bubbles.push(...splitOversizedSceneByParagraph(scene, maxLen));
      } else {
        current = scene;
      }
      continue;
    }
    const merged = `${current}\n\n---\n\n${scene}`;
    if (merged.length <= maxLen) {
      current = merged;
    } else {
      flushCurrent();
      if (scene.length > maxLen) {
        bubbles.push(...splitOversizedSceneByParagraph(scene, maxLen));
      } else {
        current = scene;
      }
    }
  }
  flushCurrent();
  return bubbles.length > 0 ? bubbles : [text];
}

const STATUS_KEY_LABELS = {
  skill_info: '技能',
  equipment_info: '装备',
  body_status: '身体状态',
  contract_info: '契约',
};

const EXACT_STATUS_NOISE = new Set([
  '-', '—', '--', '---', 'n/a', 'na', 'none', 'null', 'undefined',
  '无', '暂无', '没有', '暂无记录', '无记录', '无变化', '无异状', '无异常',
  '完好', '完好无异感', '完好无损', '正常', '一切正常', '无特殊状态',
]);

function stripBareStatusPipeChunks(segment) {
  const input = String(segment || '');
  if (!BARE_STATUS_PIPE_START_RE.test(input)) return input;
  const startRe = new RegExp(BARE_STATUS_PIPE_TAG_SOURCE, 'gi');
  let out = '';
  let cursor = 0;
  let match;
  while ((match = startRe.exec(input)) !== null) {
    const start = match.index;
    if (start < cursor) continue;
    out += input.slice(cursor, start);
    let depth = 1;
    let j = start + 1;
    while (j < input.length && depth > 0) {
      if (input[j] === '{') depth++;
      else if (input[j] === '}') depth--;
      j++;
    }
    cursor = j;
    startRe.lastIndex = cursor;
  }
  out += input.slice(cursor);
  return out;
}

function hasHtmlStatusAttr(attrs) {
  const s = String(attrs || '');
  if (!s) return false;
  HTML_STATUS_ATTR_PAIR_RE.lastIndex = 0;
  let m;
  while ((m = HTML_STATUS_ATTR_PAIR_RE.exec(s)) !== null) {
    const val = m[1] ?? m[2] ?? m[3] ?? '';
    if (!val) continue;
    const tokens = val
      .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
      .replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2')
      .toLowerCase()
      .split(/[^a-z0-9]+/)
      .filter(Boolean);
    if (
      tokens.includes('status') ||
      tokens.includes('statusbar') ||
      tokens.includes('statbar') ||
      tokens.includes('statcard') ||
      tokens.includes('statpanel') ||
      tokens.includes('statbox') ||
      tokens.includes('statgrid')
    ) {
      return true;
    }
    for (let i = 0; i < tokens.length - 1; i++) {
      if (
        tokens[i] === 'stat' &&
        ['bar', 'card', 'panel', 'box', 'widget', 'grid', 'block', 'info', 'table', 'view', 'wrap', 'wrapper'].includes(tokens[i + 1])
      ) {
        return true;
      }
    }
  }
  return false;
}

function extractPlainFromHtml(html) {
  return String(html || '')
    .replace(HTML_COMMENT_RE, ' ')
    .replace(STYLE_OR_SCRIPT_RE, ' ')
    .replace(HTML_REAL_TAG_RE, ' ')
    .replace(/&nbsp;/gi, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function classifyOwnHtmlStatusNode(
  tag,
  attrs,
  ownHtml,
  { removedAnyStatusChild = false, removedLeadingTitleChild = false } = {}
) {
  const attrStr = String(attrs || '');
  const bodyStr = String(ownHtml || '');
  if (hasHtmlStatusAttr(attrStr)) {
    return { isStatus: true, isPureTitleHeader: false };
  }

  if (BARE_STATUS_PIPE_START_RE.test(bodyStr) || /<StatusPlaceHolderImpl\b/i.test(bodyStr)) {
    const withoutPipes = stripBareStatusPipeChunks(bodyStr).replace(STATUS_PLACEHOLDER_TAG_RE, '');
    if (!extractPlainFromHtml(withoutPipes)) {
      return { isStatus: true, isPureTitleHeader: false };
    }
  }

  const ownPlain = extractPlainFromHtml(bodyStr);
  if (!ownPlain) {
    if (removedAnyStatusChild) {
      return { isStatus: true, isPureTitleHeader: false };
    }
    return { isStatus: false, isPureTitleHeader: false };
  }

  const isStyledOrSemanticContainer =
    tag === 'table' ||
    tag === 'aside' ||
    tag === 'fieldset' ||
    tag === 'footer' ||
    tag === 'header' ||
    /\b(?:style|class)\s*=/i.test(attrStr) ||
    /<(?:table|style|h[1-6]|svg|progress|meter)\b/i.test(bodyStr);
  if (!isStyledOrSemanticContainer) {
    return { isStatus: false, isPureTitleHeader: false };
  }

  HTML_STATUS_FIELD_KEY_RE.lastIndex = 0;
  const firstField = HTML_STATUS_FIELD_KEY_RE.exec(ownPlain);
  const allFields = ownPlain.match(HTML_STATUS_FIELD_KEY_RE) || [];
  const fieldCount = allFields.length;
  const hasDialogueQuotes = /“[^“”]+”|「[^「」]+」/.test(ownPlain);
  const sentenceEndCount = (ownPlain.match(/[。！？!?]/g) || []).length;

  const titleMatch = HTML_STATUS_TITLE_RE.exec(ownPlain);
  if (titleMatch && titleMatch.index <= 48) {
    const restAfterTitle = (
      ownPlain.slice(0, titleMatch.index) +
      ownPlain.slice(titleMatch.index + titleMatch[0].length)
    )
      .replace(/[\s·•|｜\-—:：✦★☆【】\[\]()（）]+/g, '')
      .trim();
    const isPureTitle = restAfterTitle.length <= 12;
    if (isPureTitle) {
      return { isStatus: true, isPureTitleHeader: true };
    }
    if (fieldCount >= 1 && ownPlain.length <= 1200) {
      return { isStatus: true, isPureTitleHeader: false };
    }
    if (ownPlain.length <= 320 && !hasDialogueQuotes && sentenceEndCount <= 2) {
      return { isStatus: true, isPureTitleHeader: false };
    }
  }

  if (removedLeadingTitleChild) {
    if (fieldCount >= 1 && ownPlain.length <= 1200) {
      return { isStatus: true, isPureTitleHeader: false };
    }
    if (ownPlain.length <= 320 && !hasDialogueQuotes && sentenceEndCount <= 1) {
      return { isStatus: true, isPureTitleHeader: false };
    }
  }

  if (
    firstField &&
    firstField.index <= 48 &&
    fieldCount >= 3 &&
    !hasDialogueQuotes &&
    sentenceEndCount <= 2 &&
    ownPlain.length <= Math.min(400, fieldCount * 45)
  ) {
    return { isStatus: true, isPureTitleHeader: false };
  }

  return { isStatus: false, isPureTitleHeader: false };
}

function stripHtmlStatusWidgets(segment) {
  const input = String(segment || '');
  if (!HTML_STATUS_CONTAINER_FAST_RE.test(input)) return input;

  const root = { type: 'root', parts: [] };
  const stack = [root];
  let cursor = 0;
  HTML_STATUS_CONTAINER_TOKEN_RE.lastIndex = 0;
  let tok;
  while ((tok = HTML_STATUS_CONTAINER_TOKEN_RE.exec(input)) !== null) {
    const tokStart = tok.index;
    const fullTok = tok[0];
    const isClosing = tok[1] === '/';
    const tag = tok[2].toLowerCase();
    const attrs = tok[3] || '';
    if (tokStart > cursor) {
      stack[stack.length - 1].parts.push({ type: 'text', value: input.slice(cursor, tokStart) });
    }
    cursor = tokStart + fullTok.length;

    if (!isClosing) {
      const isSelfClosing = /\/\s*>$/.test(fullTok);
      if (isSelfClosing) {
        if (hasHtmlStatusAttr(attrs)) {
          stack[stack.length - 1].parts.push({ type: 'text', value: '\n\n' });
        } else {
          stack[stack.length - 1].parts.push({ type: 'text', value: fullTok });
        }
      } else {
        const node = { type: 'node', tag, attrs, openTag: fullTok, closeTag: '', parts: [] };
        stack[stack.length - 1].parts.push(node);
        stack.push(node);
      }
    } else {
      let matchIdx = -1;
      for (let k = stack.length - 1; k >= 1; k--) {
        if (stack[k].tag === tag) {
          matchIdx = k;
          break;
        }
      }
      if (matchIdx >= 1) {
        while (stack.length - 1 > matchIdx) {
          stack.pop();
        }
        const closedNode = stack.pop();
        closedNode.closeTag = fullTok;
      } else {
        stack[stack.length - 1].parts.push({ type: 'text', value: fullTok });
      }
    }
  }
  if (cursor < input.length) {
    stack[stack.length - 1].parts.push({ type: 'text', value: input.slice(cursor) });
  }

  const evalNode = node => {
    let ownHtml = '';
    let hasVisibleBefore = false;
    let removedAnyStatusChild = false;
    let removedLeadingTitleChild = false;

    for (const part of node.parts) {
      if (part.type === 'text') {
        ownHtml += part.value;
        if (!hasVisibleBefore && extractPlainFromHtml(part.value)) {
          hasVisibleBefore = true;
        }
      } else {
        const childRes = evalNode(part);
        if (childRes.removed) {
          removedAnyStatusChild = true;
          if (!hasVisibleBefore && childRes.isPureTitleHeader) {
            removedLeadingTitleChild = true;
          }
          ownHtml += '\n\n';
        } else {
          ownHtml += childRes.html;
          if (!hasVisibleBefore && extractPlainFromHtml(childRes.html)) {
            hasVisibleBefore = true;
          }
        }
      }
    }

    if (node.type === 'root') {
      return { removed: false, isPureTitleHeader: false, html: ownHtml };
    }

    const decision = classifyOwnHtmlStatusNode(node.tag, node.attrs, ownHtml, {
      removedAnyStatusChild,
      removedLeadingTitleChild,
    });
    if (decision.isStatus) {
      return {
        removed: true,
        isPureTitleHeader: decision.isPureTitleHeader,
        html: '\n\n',
      };
    }
    return {
      removed: false,
      isPureTitleHeader: false,
      html: `${node.openTag}${ownHtml}${node.closeTag}`,
    };
  };

  return evalNode(root).html;
}

function extractCustomStatusBlocks(text) {
  const statusBlocks = [];
  const stripped = mapOutsideFencedCode(text, seg => {
    let out = seg.replace(STATUS_TAG_RE, (_full, _tag, inner) => {
      const cleaned = String(inner || '').trim();
      if (cleaned) statusBlocks.push(cleaned);
      return '\n\n';
    });
    // Fallback for truncated unclosed <status> / <status_bar> / <statusbar> at the tail
    out = out.replace(UNCLOSED_STATUS_TAIL_RE, (_full, _tag, inner) => {
      const withoutTrailingOptions = String(inner || '')
        .replace(OPTION_TAG_RE, '')
        .replace(UNCLOSED_OPTION_TAIL_RE, '')
        .trim();
      if (withoutTrailingOptions) statusBlocks.push(withoutTrailingOptions);
      return '\n\n';
    });
    out = out
      .replace(ORPHAN_STATUS_CLOSE_RE, '')
      .replace(STATUS_PLACEHOLDER_TAG_RE, '');
    return out;
  });
  return { statusBlocks, stripped };
}

function stripStatusBlocksForWeChat(text, { stripHtml = true } = {}) {
  const { stripped } = extractCustomStatusBlocks(String(text || ''));
  return mapOutsideFencedCode(stripped, seg => {
    let out = stripBareStatusPipeChunks(seg);
    if (stripHtml !== false) {
      out = stripHtmlStatusWidgets(out);
    }
    return out;
  });
}

function isImagePlaceholder(value) {
  const s = String(value || '').trim();
  if (!s) return false;
  if (/^https?:\/\//i.test(s)) return true;
  if (/^(?:your_)?image(?:_url)?$/i.test(s)) return true;
  if (/^(?:avatar|portrait|img)_url$/i.test(s)) return true;
  if (/^\S+\.(?:png|jpe?g|webp|gif|bmp|svg)(?:\?\S*)?$/i.test(s)) return true;
  return false;
}

function isStatusPlaceholderNoise(value) {
  const s = String(value || '').trim();
  if (!s) return true;
  const lower = s.toLowerCase();
  if (EXACT_STATUS_NOISE.has(lower)) return true;
  const parenMatch = /^(?:无|暂无|没有)[（(]([^）)]+)[）)]$/.exec(s);
  if (parenMatch) {
    const inner = parenMatch[1].trim();
    // Only filter empty or pure gender/empty placeholders; preserve meaningful parenthetical notes
    return !inner || /^(?:男性|女性|男|女|无|暂无)$/.test(inner);
  }
  return false;
}

function sanitizeStatusFieldText(value) {
  let out = String(value || '');
  out = out
    .replace(FULL_HTML_DOC_RE, '')
    .replace(HTML_COMMENT_RE, '')
    .replace(STYLE_OR_SCRIPT_RE, '')
    .replace(/<br\s*\/?>/gi, ' ')
    .replace(HTML_REAL_TAG_RE, '')
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'");
  out = stripHeadingHashes(out);
  return out.replace(/\s+/g, ' ').trim();
}

function inlineCodeSafe(value) {
  return String(value || '').replace(/`/g, "'").trim();
}

function extractBalancedStatusPipeChunks(merged) {
  const pipeChunks = [];
  let remainder = '';
  let i = 0;
  while (i < merged.length) {
    if (merged[i] === '{') {
      let depth = 1;
      let j = i + 1;
      while (j < merged.length && depth > 0) {
        if (merged[j] === '{') depth++;
        else if (merged[j] === '}') depth--;
        j++;
      }
      if (depth === 0) {
        const inner = merged.slice(i + 1, j - 1);
        if (inner.includes('|')) {
          pipeChunks.push(inner);
          remainder += '\n';
        } else {
          remainder += merged.slice(i, j);
        }
        i = j;
        continue;
      }
    }
    remainder += merged[i];
    i++;
  }
  return { pipeChunks, remainder };
}

function stripVerboseParens(value) {
  const original = String(value || '').trim();
  if (!original) return '';
  let out = original;
  for (let pass = 0; pass < 6; pass++) {
    const next = out
      .replace(/（[^（）()]*）/g, '')
      .replace(/\([^（）()]*\)/g, '');
    if (next === out) break;
    out = next;
  }
  out = out
    .replace(/\s{2,}/g, ' ')
    .replace(/([，、；：,;:])\s*\1+/g, '$1')
    .replace(/^[，、；：,;:·\s]+|[，、；：,;:·\s]+$/g, '')
    .trim();
  return out || original;
}

function truncateCompactText(value, maxChars) {
  const str = String(value || '').trim();
  if (!str) return '';
  const chars = [...str];
  if (chars.length <= maxChars) return str;
  const sliced = chars.slice(0, Math.max(1, maxChars - 1)).join('')
    .replace(/[，、；：,;:·\s]+$/g, '')
    .trim();
  return `${sliced || chars.slice(0, Math.max(1, maxChars - 1)).join('')}…`;
}

function compactPipeItems(values, maxChars) {
  const seen = new Set();
  const cleaned = [];
  for (const raw of values) {
    const item = stripVerboseParens(raw)
      .replace(/^(?:当前|目前|随身|持有|装备|佩戴|身穿)[：:]\s*/, '')
      .trim();
    if (!item || isStatusPlaceholderNoise(item)) continue;
    if (seen.has(item)) continue;
    seen.add(item);
    cleaned.push(item);
  }
  if (cleaned.length === 0) return '';
  return truncateCompactText(cleaned.join(' · '), maxChars);
}

function parseCustomStatusToMarkdown(rawBlocks, { compact = true } = {}) {
  if (!Array.isArray(rawBlocks) || rawBlocks.length === 0) return '';
  const merged = rawBlocks.map(b => String(b || '').trim()).filter(Boolean).join('\n');
  if (!merged) return '';

  const lines = [];
  let hasHiddenOrTruncated = false;
  const { pipeChunks, remainder } = extractBalancedStatusPipeChunks(merged);

  for (const chunk of pipeChunks) {
    const parts = chunk.split('|').map(p => sanitizeStatusFieldText(p));
    const rawKey = (parts[0] || '').trim();
    if (!rawKey) continue;
    const keyLower = rawKey.toLowerCase();
    const rawValues = parts.slice(1);

    if (keyLower === 'basic_info') {
      // Strip image URLs first while preserving positional slots for time / location / identity / recent
      const slots = rawValues.filter(v => !isImagePlaceholder(v));
      if (slots.length === 0) continue;
      const time = !isStatusPlaceholderNoise(slots[0]) ? slots[0] : '';
      const location = !isStatusPlaceholderNoise(slots[1]) ? slots[1] : '';
      const identity = !isStatusPlaceholderNoise(slots[2]) ? slots[2] : '';
      const recent = slots.slice(3).filter(v => !isStatusPlaceholderNoise(v)).join(' · ');
      if (compact) {
        const capsules = [];
        if (time) capsules.push(`\`${inlineCodeSafe(stripVerboseParens(time))}\``);
        if (location) capsules.push(`\`${inlineCodeSafe(stripVerboseParens(location))}\``);
        if (capsules.length > 0) lines.push(`- ${capsules.join(' · ')}`);
        if (identity) {
          const compactId = truncateCompactText(stripVerboseParens(identity), 60);
          if (compactId !== identity) hasHiddenOrTruncated = true;
          lines.push(`- **身份**：${compactId}`);
        }
        if (recent) {
          const compactRecent = truncateCompactText(stripVerboseParens(recent), 60);
          if (compactRecent !== recent) hasHiddenOrTruncated = true;
          lines.push(`- **近况**：${compactRecent}`);
        }
      } else {
        const timeLoc = [];
        if (time) timeLoc.push(`**时间**：\`${inlineCodeSafe(time)}\``);
        if (location) timeLoc.push(`**地点**：\`${inlineCodeSafe(location)}\``);
        if (timeLoc.length > 0) lines.push(`- ${timeLoc.join(' · ')}`);
        if (identity) lines.push(`- **身份**：${identity}`);
        if (recent) lines.push(`- **近况**：${recent}`);
      }
      continue;
    }

    const filtered = rawValues.filter(v => !isStatusPlaceholderNoise(v));
    if (filtered.length === 0) continue;

    if (compact) {
      if (keyLower === 'body_status' || keyLower === 'skill_info') {
        hasHiddenOrTruncated = true;
        continue;
      }
      if (keyLower === 'equipment_info') {
        const compactEquip = compactPipeItems(filtered, 70);
        if (compactEquip) {
          if (compactEquip !== filtered.join(' · ')) hasHiddenOrTruncated = true;
          lines.push(`- **关键持有**：${compactEquip}`);
        }
        continue;
      }
      if (keyLower === 'contract_info') {
        const compactContract = compactPipeItems(filtered, 60);
        if (compactContract) {
          if (compactContract !== filtered.join(' · ')) hasHiddenOrTruncated = true;
          lines.push(`- **契约**：${compactContract}`);
        }
        continue;
      }
      const label = STATUS_KEY_LABELS[keyLower] || rawKey;
      const compactVal = compactPipeItems(filtered, 60);
      if (compactVal) {
        if (compactVal !== filtered.join(' · ')) hasHiddenOrTruncated = true;
        lines.push(`- **${label}**：${compactVal}`);
      }
      continue;
    }

    const label = STATUS_KEY_LABELS[keyLower] || rawKey;
    lines.push(`- **${label}**：${filtered.join(' · ')}`);
  }

  const cleanedRemainder = stripHeadingHashes(
    remainder
      .replace(FULL_HTML_DOC_RE, '')
      .replace(HTML_COMMENT_RE, '')
      .replace(STYLE_OR_SCRIPT_RE, '')
      .replace(/<br\s*\/?>/gi, '\n')
      .replace(HTML_REAL_TAG_RE, '')
  );
  for (const rawLine of cleanedRemainder.split(/\r?\n/)) {
    const item = rawLine.replace(/^\s*[-*•·]+\s*/, '').trim();
    if (!item || isStatusPlaceholderNoise(item)) continue;
    if (compact) {
      const compactItem = truncateCompactText(stripVerboseParens(item), 60);
      if (compactItem !== item) hasHiddenOrTruncated = true;
      lines.push(`- ${compactItem}`);
    } else {
      lines.push(`- ${item}`);
    }
  }

  if (lines.length === 0) return '';
  if (compact) {
    const hint = hasHiddenOrTruncated ? '\n\n> 发送 `/state` 查看完整状态' : '';
    return `📋 **状态速览**\n\n${lines.join('\n')}${hint}`;
  }
  return `📋 **完整状态栏**\n\n${lines.join('\n')}`;
}

function renderCustomStatusCard(rawBlocks, opts = {}) {
  return parseCustomStatusToMarkdown(rawBlocks, opts);
}

function hasStructuredPipeStatus(blocks) {
  if (!Array.isArray(blocks) || blocks.length === 0) return false;
  return blocks.some(b => /\{[^{}|\n]+\|[^}]*\}/.test(String(b || '')));
}

function isHtmlHeavyStatusBlock(block) {
  const s = String(block || '');
  return /<(?:div|table|section|article|style|script|header|footer)\b/i.test(s);
}

function extractCustomStatusBlocksFromTurn(turn, formatter) {
  const rawSource = String(turn?.displayNarrative ?? turn?.narrative ?? '').trim();
  const narrativeSource = String(turn?.narrative ?? turn?.displayNarrative ?? '').trim();
  const narrNoThink = typeof formatter?.extractThinkingBlocks === 'function'
    ? formatter.extractThinkingBlocks(narrativeSource).stripped
    : narrativeSource;
  const narrBlocks = extractCustomStatusBlocks(narrNoThink).statusBlocks;
  if (hasStructuredPipeStatus(narrBlocks)) {
    return narrBlocks;
  }
  if (narrBlocks.length > 0 && !narrBlocks.every(isHtmlHeavyStatusBlock)) {
    return narrBlocks;
  }
  if (rawSource && rawSource !== narrativeSource) {
    const rawNoThink = typeof formatter?.extractThinkingBlocks === 'function'
      ? formatter.extractThinkingBlocks(rawSource).stripped
      : rawSource;
    const rawBlocks = extractCustomStatusBlocks(rawNoThink).statusBlocks;
    if (hasStructuredPipeStatus(rawBlocks)) {
      return rawBlocks;
    }
    if (narrBlocks.length > 0) return narrBlocks;
    return rawBlocks;
  }
  return narrBlocks;
}

const OPTION_XML_TAG_RE = /<\/?options?\b[^>]*>/gi;
const OPTION_ITEM_TAG_RE = /<option\b[^>]*>([\s\S]*?)<\/option>/gi;
const LEADING_OPTION_EMOJI_RE = /^((?:[\p{Extended_Pictographic}\u2600-\u27BF](?:\uFE0F|\p{Emoji_Modifier})*(?:\u200D[\p{Extended_Pictographic}\u2600-\u27BF](?:\uFE0F|\p{Emoji_Modifier})*)*))\s*/u;
const LEADING_OPTION_NUM_RE = /^\s*(?:\*\*\s*(?:\d{1,2})\s*(?:[.、．)）]|:(?!\d)|：(?!\d))\s*\*\*|(?:\d{1,2})\s*(?:[.、．)）]|:(?!\d)|：(?!\d)))\s*/;
const GENERIC_OPTION_LABEL_RE = /^(?:选项\s*\d+|行动)$/;

function stripOptionXmlTags(value) {
  return String(value || '')
    .replace(OPTION_XML_TAG_RE, '')
    .replace(/<\/?(?:choice|action|branch|suggestion)s?\b[^>]*>/gi, '')
    .trim();
}

function stripOuterOptionBrackets(value) {
  let out = String(value || '').trim();
  for (let i = 0; i < 6; i++) {
    const prev = out;
    out = out
      .replace(/^\*\*([\s\S]+?)\*\*$/, '$1')
      .replace(/^\[([\s\S]+?)\]$/, '$1')
      .replace(/^【([\s\S]+?)】$/, '$1')
      .trim();
    if (out === prev) break;
  }
  return out;
}

function cleanOptionLabelAndEmoji(rawLabel) {
  let s = stripOptionXmlTags(rawLabel).replace(/^[-*•]\s+/, '').trim();
  let emoji = '';
  for (let i = 0; i < 6; i++) {
    const prev = s;
    s = s.replace(LEADING_OPTION_NUM_RE, '').trim();
    if (!emoji) {
      const em = LEADING_OPTION_EMOJI_RE.exec(s);
      if (em) {
        emoji = em[1].trim();
        s = s.slice(em[0].length).trim();
      }
    }
    s = stripOuterOptionBrackets(s);
    s = s.replace(/[：:]\s*$/, '').trim();
    if (s === prev) break;
  }
  s = stripOuterOptionBrackets(s).replace(LEADING_OPTION_NUM_RE, '').replace(/[：:]\s*$/, '').trim();
  if (GENERIC_OPTION_LABEL_RE.test(s)) s = '';
  return { emoji, label: s };
}

function parseRawOptionLine(rawLine) {
  let cleaned = stripOptionXmlTags(rawLine)
    .replace(/\s*\r?\n\s*/g, ' ')
    .replace(/^[-*•]\s+/, '')
    .trim();
  if (!cleaned) return null;

  for (let i = 0; i < 3; i++) {
    const next = cleaned.replace(LEADING_OPTION_NUM_RE, '').trim();
    if (next === cleaned) break;
    cleaned = next;
  }
  if (!cleaned) return null;

  let emoji = '';
  const em = LEADING_OPTION_EMOJI_RE.exec(cleaned);
  if (em) {
    const afterEmoji = cleaned.slice(em[0].length).trim();
    let afterEmojiNoNum = afterEmoji.replace(/^[-*•]\s+/, '').trim();
    let strippedNumAfterEmoji = false;
    for (let i = 0; i < 3; i++) {
      const next = afterEmojiNoNum.replace(LEADING_OPTION_NUM_RE, '').trim();
      if (next === afterEmojiNoNum) break;
      afterEmojiNoNum = next;
      strippedNumAfterEmoji = true;
    }
    if (strippedNumAfterEmoji && afterEmojiNoNum) {
      emoji = em[1].trim();
      cleaned = afterEmojiNoNum;
    } else if (/^(?:\*\*|\[|【)/.test(afterEmoji)) {
      // Keep emoji as prefix when followed by a bracketed/bold label; otherwise keep inside text
      emoji = em[1].trim();
      cleaned = afterEmoji;
    }
  }

  let label = '';
  let text = cleaned;

  const bracketed = /^(?:\*\*(\[+[^\]]{1,32}\]+|【+[^】]{1,32}】+|[^*：:]{1,24})\*\*|(\[+[^\]]{1,32}\]+)|(【+[^】]{1,32}】+))\s*(?:[：:]\s*|\s+)(.+)$/.exec(cleaned);
  if (bracketed) {
    const rawCat = bracketed[1] || bracketed[2] || bracketed[3] || '';
    const rest = (bracketed[4] || '').trim();
    if (rest) {
      const cleanedCat = cleanOptionLabelAndEmoji(rawCat);
      if (!emoji && cleanedCat.emoji) emoji = cleanedCat.emoji;
      label = cleanedCat.label;
      text = rest;
    }
  } else {
    const colonLabeled = /^([^\s：:*\[\]【】]{1,12})\s*[：:]\s*(.+)$/.exec(cleaned);
    if (colonLabeled) {
      const rawCat = colonLabeled[1] || '';
      const rest = (colonLabeled[2] || '').trim();
      if (rest) {
        const cleanedCat = cleanOptionLabelAndEmoji(rawCat);
        if (!emoji && cleanedCat.emoji) emoji = cleanedCat.emoji;
        label = cleanedCat.label;
        text = rest;
      }
    }
  }

  text = stripOptionXmlTags(text).replace(/^[：:]\s*/, '').trim();
  if (!text) return null;
  return {
    ...(emoji ? { emoji } : {}),
    label,
    category: label || '行动',
    text,
  };
}

function sanitizeWeChatOptionEntry(entry) {
  if (typeof entry === 'string') {
    return parseRawOptionLine(entry);
  }
  if (!entry || typeof entry !== 'object') return null;
  let text = stripOptionXmlTags(entry.text ?? '');
  let emoji = stripOptionXmlTags(entry.emoji ?? '').trim();
  const rawLabel = stripOptionXmlTags(entry.label ?? entry.category ?? '');
  const labelInfo = cleanOptionLabelAndEmoji(rawLabel);
  if (!emoji && labelInfo.emoji) emoji = labelInfo.emoji;
  let label = labelInfo.label;

  text = text.replace(/\s*\r?\n\s*/g, ' ').replace(/^[-*•]\s+/, '').trim();
  for (let i = 0; i < 3; i++) {
    const next = text.replace(LEADING_OPTION_NUM_RE, '').trim();
    if (next === text) break;
    text = next;
  }
  text = text.replace(/^[：:]\s*/, '').trim();

  if (!text && rawLabel) {
    return parseRawOptionLine(rawLabel);
  }
  if (!text) return null;

  // Check if text itself starts with an inline [label] / 【label】 / **[label]** (or emoji + number prefix)
  const parsedFromText = parseRawOptionLine(text);
  if (parsedFromText && (parsedFromText.label || (!label && parsedFromText.emoji && parsedFromText.text !== text))) {
    if (!label || label === parsedFromText.label) {
      label = parsedFromText.label || label;
      if (!emoji && parsedFromText.emoji) emoji = parsedFromText.emoji;
      text = parsedFromText.text;
    }
  }

  text = stripOptionXmlTags(text).replace(/^[：:]\s*/, '').trim();
  if (!text) return null;
  return {
    ...(emoji ? { emoji } : {}),
    label,
    category: label || '行动',
    text,
  };
}

function extractXmlOptionItemsFromText(sourceText) {
  const text = String(sourceText || '').trim();
  if (!text) return [];
  // Prefer <option> tags inside the last <options>...</options> block
  let lastContainerBody = '';
  mapOutsideFencedCode(text, seg => {
    OPTION_TAG_RE.lastIndex = 0;
    let m;
    while ((m = OPTION_TAG_RE.exec(seg)) !== null) {
      if (m[2]?.trim() && /<option\b/i.test(m[2])) {
        lastContainerBody = m[2].trim();
      }
    }
    return seg;
  });

  const scanTarget = lastContainerBody || text;
  const items = [];
  mapOutsideFencedCode(scanTarget, seg => {
    OPTION_ITEM_TAG_RE.lastIndex = 0;
    let m;
    while ((m = OPTION_ITEM_TAG_RE.exec(seg)) !== null) {
      const parsed = parseRawOptionLine(m[1]);
      if (parsed) items.push(parsed);
    }
    return seg;
  });
  return items;
}

function stripOptionBlocksForWeChat(text) {
  return mapOutsideFencedCode(String(text || ''), seg =>
    seg
      .replace(OPTION_TAG_RE, '\n\n')
      .replace(UNCLOSED_OPTION_TAIL_RE, '\n\n')
      .replace(OPTION_ITEM_TAG_RE, '\n\n')
  );
}

function extractLocalTurnOptions(turn, formatter) {
  const candidates = [];
  const narr = String(turn?.narrative ?? '').trim();
  const disp = String(turn?.displayNarrative ?? '').trim();
  if (narr) candidates.push(narr);
  if (disp && disp !== narr) candidates.push(disp);

  for (const raw of candidates) {
    const noThink = typeof formatter?.extractThinkingBlocks === 'function'
      ? formatter.extractThinkingBlocks(raw).stripped
      : raw;
    OPTION_TAG_RE.lastIndex = 0;
    let match;
    let lastBody = '';
    while ((match = OPTION_TAG_RE.exec(noThink)) !== null) {
      if (match[2]?.trim()) lastBody = match[2].trim();
    }
    if (!lastBody) continue;
    const parsed = [];
    for (const rawLine of lastBody.split(/\r?\n/)) {
      const item = parseRawOptionLine(rawLine);
      if (item) parsed.push(item);
    }
    if (parsed.length > 0) return parsed;
  }
  return [];
}

function extractWeChatOptions(turn, formatter) {
  if (!turn || typeof turn !== 'object') return [];
  const candidates = [];
  const narr = String(turn.narrative ?? '').trim();
  const disp = String(turn.displayNarrative ?? '').trim();
  if (narr) candidates.push(narr);
  if (disp && disp !== narr) candidates.push(disp);

  // 1. Prioritize explicit <option>...</option> items (numbered or unnumbered, with or without emoji/label)
  for (const raw of candidates) {
    const noThink = typeof formatter?.extractThinkingBlocks === 'function'
      ? formatter.extractThinkingBlocks(raw).stripped
      : raw;
    const xmlItems = extractXmlOptionItemsFromText(noThink);
    if (xmlItems.length > 0) return xmlItems;
  }

  // 2. Stored structured turn.options (always sanitized)
  if (Array.isArray(turn.options) && turn.options.length > 0) {
    const sanitized = turn.options.map(sanitizeWeChatOptionEntry).filter(Boolean);
    if (sanitized.length > 0) return sanitized;
  }

  // 3. Upstream formatter.extractTurnOptions (sanitized)
  if (typeof formatter?.extractTurnOptions === 'function') {
    const upstream = formatter.extractTurnOptions(turn);
    if (Array.isArray(upstream) && upstream.length > 0) {
      const sanitized = upstream.map(sanitizeWeChatOptionEntry).filter(Boolean);
      if (sanitized.length > 0) return sanitized;
    }
  }

  // 4. Local <options> / <choices> numbered/labeled fallback
  return extractLocalTurnOptions(turn, formatter);
}

function formatOptionForQuickReply(opt) {
  if (!opt || !opt.text) return '';
  if (opt.label) {
    return opt.emoji ? `${opt.emoji} [${opt.label}]：${opt.text}` : `[${opt.label}]：${opt.text}`;
  }
  return opt.emoji ? `${opt.emoji} ${opt.text}` : opt.text;
}

function extractSelectableOptionsForPreTurn(turns, card, cfg, formatter) {
  const previous = Array.isArray(turns) ? turns.at(-1) : null;
  if (previous?.userOnly) return [];
  if (previous) {
    const extracted = extractWeChatOptions(previous, formatter);
    if (extracted.length > 0) {
      return extracted.map(formatOptionForQuickReply).filter(Boolean);
    }
  }
  let sourceText = previous?.narrative ?? '';
  if (!sourceText && (!Array.isArray(turns) || turns.length === 0) && card) {
    const altIdx = cfg?.activeGreetingIndices?.[cfg?.activeCardId || ''];
    const alts = Array.isArray(card.alternateGreetings) ? card.alternateGreetings : [];
    sourceText = (typeof altIdx === 'number' && altIdx > 0 && alts[altIdx - 1])
      ? String(alts[altIdx - 1])
      : String(card.firstMessage || '');
  }
  if (!sourceText) return [];
  return extractWeChatOptions({ narrative: sourceText }, formatter)
    .map(formatOptionForQuickReply)
    .filter(Boolean);
}

function buildBasicStatsLine(turn) {
  const s = turn?.statsSnapshot;
  if (!s || typeof s !== 'object') return '';
  const items = [];
  if (s.timeOfDay?.trim()) items.push(`时辰 \`${s.timeOfDay.trim()}\``);
  if (s.location?.trim()) items.push(`地点 \`${s.location.trim()}\``);
  if (s.mood?.trim()) items.push(`情绪 \`${s.mood.trim()}\``);
  if (s.outfit?.trim()) items.push(`衣着 \`${s.outfit.trim()}\``);
  if (typeof s.affection === 'number' && Number.isFinite(s.affection)) {
    items.push(`好感 \`${s.affection}\``);
  }
  return items.length > 0 ? `> **状态** · ${items.join(' · ')}` : '';
}

function buildWeChatMvuBlock(turn, { userName, charName, mvuFormatter }) {
  if (!turn?.statData || typeof mvuFormatter?.buildMvuStatusSections !== 'function') return '';
  const sections = mvuFormatter.buildMvuStatusSections(turn.statData, {
    userName,
    charName,
    useCodeTicks: true,
  });
  if (!Array.isArray(sections) || sections.length === 0) return '';
  const blocks = sections.map(sec => {
    const lines = (sec.lines || []).map(l => String(l).trim()).filter(Boolean);
    return `**▸ ${sec.title}**\n${lines.join('\n')}`;
  });
  return `**实时状态**\n\n${blocks.join('\n\n')}`;
}

function buildWeChatOptionsBlock(turn, formatter) {
  const options = extractWeChatOptions(turn, formatter);
  if (!Array.isArray(options) || options.length === 0) return '';
  const lines = options
    .map((o, idx) => {
      const text = String(o?.text || '').trim();
      if (!text) return '';
      const label = String(o?.label || '').trim();
      const emoji = String(o?.emoji || '').trim();
      if (label) {
        return emoji
          ? `${idx + 1}. **${emoji} [${label}]** ${text}`
          : `${idx + 1}. **[${label}]** ${text}`;
      }
      return emoji ? `${idx + 1}. ${emoji} ${text}` : `${idx + 1}. ${text}`;
    })
    .filter(Boolean);
  return lines.length > 0 ? `**可选行动**（回复数字或直接输入）\n${lines.join('\n')}` : '';
}

async function loadTurnRenderDeps(ctx) {
  const formatter = await load('core/im-formatter');
  const mvuFormatter = await load('core/mvu-status-formatter').catch(() => null);
  return { formatter, mvuFormatter, types: ctx.types };
}

function formatWeChatTurnMessages({ turn, charName, format, formatter, types }) {
  const defaults = typeof types?.createDefaultImOutputFormat === 'function'
    ? types.createDefaultImOutputFormat()
    : {
        mode: 'clean',
        includeThinking: false,
        includeHeader: true,
        includeStats: false,
        statsDetail: 'mvu',
        includeOptions: true,
        includeSummary: false,
        stripHtmlWidgets: true,
        stripCustomTags: true,
      };
  const fmt = { ...defaults, ...(format || {}) };
  const narrTrimmed = typeof turn.narrative === 'string' ? turn.narrative.trim() : '';
  const dispTrimmed = typeof turn.displayNarrative === 'string' ? turn.displayNarrative.trim() : '';
  const rawSource = dispTrimmed || narrTrimmed;
  const narrativeSource = narrTrimmed || dispTrimmed;

  const sourceForThinking = fmt.mode === 'raw' ? rawSource : narrativeSource;
  const extracted = typeof formatter?.extractThinkingBlocks === 'function'
    ? formatter.extractThinkingBlocks(sourceForThinking)
    : { thinking: [], stripped: sourceForThinking };
  const allThinking = [
    ...(turn.thought?.trim() ? [turn.thought.trim()] : []),
    ...(extracted.thinking || []),
  ].filter(Boolean);

  const primarySections = [];
  if (fmt.includeHeader !== false) {
    const who = String(charName || '').trim() || '角色';
    primarySections.push(`✦ **${who}** · \`#${turn.index}\``);
  }

  if (fmt.mode === 'raw') {
    const rawBody = normalizeWhitespace(rawSource);
    if (fmt.includeThinking && turn.thought?.trim() && !rawSource.includes(turn.thought.trim())) {
      primarySections.push(quoteLines(turn.thought.trim(), '思考过程'));
    }
    if (rawBody) primarySections.push(rawBody);
  } else if (fmt.mode === 'summary') {
    const summary = turn.memorySummary?.trim();
    if (summary) {
      primarySections.push(summary);
    } else {
      const stripHtml = fmt.stripHtmlWidgets !== false;
      const withoutMeta = stripStatusBlocksForWeChat(
        stripOptionBlocksForWeChat(extracted.stripped),
        { stripHtml }
      );
      const fallback = cleanProseForWeChat(withoutMeta, formatter, {
        stripHtml,
        stripCustom: fmt.stripCustomTags !== false,
      });
      if (fallback) {
        primarySections.push(fallback.length > 400 ? `${fallback.slice(0, 400).trim()}…` : fallback);
      }
    }
  } else {
    if (fmt.includeThinking && allThinking.length > 0) {
      primarySections.push(quoteLines(allThinking.join('\n\n'), '思考过程'));
    }
    const stripHtml = fmt.stripHtmlWidgets !== false;
    const proseWithoutMeta = stripStatusBlocksForWeChat(
      stripOptionBlocksForWeChat(extracted.stripped),
      { stripHtml }
    );
    const cleanBody = cleanProseForWeChat(proseWithoutMeta, formatter, {
      stripHtml,
      stripCustom: fmt.stripCustomTags !== false,
    });
    if (cleanBody) primarySections.push(enhanceNarrativeBreathing(cleanBody));
  }

  // Per-turn replies never render any status bar block (no custom <status> card, no MVU block, no basic stats line).
  const cardSections = [];
  if (fmt.includeOptions !== false) {
    const optBlock = buildWeChatOptionsBlock(turn, formatter);
    if (optBlock) cardSections.push(optBlock);
  }

  if (fmt.includeSummary && fmt.mode !== 'summary' && turn.memorySummary?.trim()) {
    cardSections.push(quoteLines(turn.memorySummary.trim(), '本轮摘要'));
  }

  const primaryText = normalizeWhitespace(primarySections.filter(Boolean).join('\n\n'));
  const primaryBubbles = splitPrimaryBubblesByScene(primaryText);
  const cardText = normalizeWhitespace(cardSections.filter(Boolean).join('\n\n---\n\n'));
  const messages = [...primaryBubbles, cardText].filter(Boolean);
  const formattedText = normalizeWhitespace([primaryText, cardText].filter(Boolean).join('\n\n---\n\n'));
  return { primaryText, cardText, messages, formattedText };
}

function formatWeChatTurnOutput(opts) {
  return formatWeChatTurnMessages(opts).formattedText;
}

function normalizeSlashReply(slashCmd, rawText) {
  const text = normalizeWhitespace(stripHeadingHashes(rawText));
  if (!text) return '';

  if (slashCmd === '/ping' || slashCmd === '/status') {
    const lines = text.split('\n').map(l => l.trim()).filter(Boolean);
    const body = [];
    for (const line of lines) {
      if (line.startsWith('✦')) continue;
      if (line.startsWith('RP 绑定窗口：')) {
        body.push('- 通道状态：`微信本地直连`');
        continue;
      }
      if (line.startsWith('角色：')) {
        const m = /^角色：(.+?)\s*·\s*存档：(.+?)\s*·\s*当前楼层：#(\d+)$/.exec(line);
        if (m) {
          body.push(`- 角色：**${m[1].trim()}**`);
          body.push(`- 存档：\`${m[2].trim()}\` · 楼层 \`#${m[3]}\``);
          continue;
        }
      }
      if (line.startsWith('运行状态：')) {
        body.push(`- 运行状态：\`${line.slice('运行状态：'.length).trim()}\``);
        continue;
      }
      if (line.startsWith('输出模式：')) {
        const cleaned = line
          .slice('输出模式：'.length)
          .replace(/[，,]\s*样式=[^）)]+/g, '')
          .replace(/([（(])\s*样式=[^，,）)]+[，,]\s*/g, '$1')
          .replace(/[（(]\s*样式=[^）)]+[）)]/g, '')
          .trim();
        body.push(`- 输出模式：${cleaned}`);
        continue;
      }
      body.push(`- ${line}`);
    }
    return body.length > 0 ? `⚪ **酒馆通道状态**\n\n${body.join('\n')}` : text;
  }

  if (slashCmd === '/format') {
    const stripDiscordStyle = s => s
      .replace(/\s*\|\s*样式=[^\n|]+/g, '')
      .replace(/\s*style=(?:prose|embed|plain)\b/gi, '')
      .trim();
    if (text.startsWith('🎨 当前输出配置：')) {
      const allLines = text.split('\n');
      const firstLine = stripDiscordStyle(allLines[0].replace(/^🎨\s*当前输出配置：/, '').trim());
      const kv = firstLine.split('|').map(p => p.trim()).filter(Boolean).map(p => {
        const eqIdx = p.indexOf('=');
        return eqIdx >= 0
          ? `- ${p.slice(0, eqIdx).trim()}：\`${p.slice(eqIdx + 1).trim()}\``
          : `- ${p}`;
      });
      const extraLines = allLines
        .slice(1)
        .map(l => l.trim())
        .filter(l => l && !/style=(?:prose|embed|plain)\b/i.test(l))
        .map(l => stripDiscordStyle(l))
        .filter(Boolean);
      const extraBlock = extraLines.length > 0 ? `\n\n${extraLines.join('\n')}` : '';
      return `⚪ **当前输出格式**\n\n${kv.join('\n')}${extraBlock}\n\n示例：\`/format clean stats=mvu\` · \`/format clean think=on stats=basic\``;
    }
    if (text.startsWith('✅ 已更新输出格式：')) {
      const rest = stripDiscordStyle(text.replace(/^✅\s*已更新输出格式：/, '').trim());
      const kv = rest.split('|').map(p => p.trim()).filter(Boolean).map(p => {
        const [k, v] = p.split('=');
        return v !== undefined ? `${k.trim()} \`${v.trim()}\`` : p;
      });
      return `🟢 **已更新输出格式**\n\n- ${kv.join(' · ')}`;
    }
    return stripDiscordStyle(text);
  }

  if (slashCmd === '/cards' || slashCmd === '/card') {
    if (text.startsWith('🎭 角色卡列表')) {
      const lines = text.split('\n').slice(1).map(l => l.trim().replace(/\s*●\s*当前$/, ' `当前`')).filter(Boolean);
      return `⚪ **角色卡列表** · 共 \`${lines.length}\` 张\n\n${lines.join('\n')}\n\n使用 \`/card <序号|名称>\` 切换角色`;
    }
    if (text.startsWith('✅ 已切换角色卡为：')) {
      return `🟢 **已切换角色卡**\n\n- ${text.replace(/^✅\s*已切换角色卡为：/, '').trim()}`;
    }
    if (text.startsWith('⚠️')) {
      return `🟡 **角色卡切换提示**\n\n${text.replace(/^⚠️\s*/, '').replace('/cards', '`/cards`')}`;
    }
    if (text === '当前尚未导入任何角色卡。') {
      return '⚪ **角色卡列表**\n\n当前尚未导入任何角色卡，请用微信「＋ → 文件」发送 `.png` 或 `.json` 角色卡。';
    }
  }

  if (slashCmd === '/slots' || slashCmd === '/slot') {
    if (text.startsWith('🗂️')) {
      const allLines = text.split('\n').map(l => l.trim()).filter(Boolean);
      const header = allLines[0].replace(/^🗂️\s*/, '').replace(/：$/, '');
      const items = allLines
        .slice(1)
        .filter(l => !l.startsWith('发送 /slot'))
        .map(l => l.replace(/\s*●\s*当前$/, ' `当前`'));
      return `⚪ **${header}**\n\n${items.join('\n')}\n\n使用 \`/slot <序号>\` 切换 · \`/slot new\` 新开周目`;
    }
    if (text.startsWith('✅')) {
      return `🟢 **存档已更新**\n\n- ${text.replace(/^✅\s*/, '')}`;
    }
    if (text.startsWith('⚠️')) {
      return `🟡 **存档操作提示**\n\n${text.replace(/^⚠️\s*/, '').replace('/slots', '`/slots`')}`;
    }
  }

  if (slashCmd === '/mvu' || slashCmd === '/state') {
    if (text.startsWith('📊 ')) {
      const [first, ...rest] = text.split('\n');
      const title = first.replace(/^📊\s*/, '').trim();
      return normalizeWhitespace(`⚪ **${title}**\n\n${rest.join('\n')}`);
    }
  }

  if (slashCmd === '/rollback') {
    if (text.startsWith('✅')) {
      const [first, ...rest] = text.split('\n');
      const detail = first.replace(/^✅\s*/, '').trim();
      return normalizeWhitespace(`🟢 **已撤回楼层**\n\n${detail}${rest.length ? '\n\n' + rest.join('\n') : ''}`);
    }
    if (text.startsWith('⚠️')) {
      return `🟡 **无法撤回**\n\n${text.replace(/^⚠️\s*/, '')}`;
    }
  }

  return text;
}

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
    shared.latestOptions = latest ? extractWeChatOptions(latest) : [];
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
    const hasSpreset = (raw.extensions?.SPreset && typeof raw.extensions.SPreset === 'object' && !Array.isArray(raw.extensions.SPreset))
      ? saveSpresetExtension(dataDir, preset.id, raw.extensions.SPreset)
      : false;
    ctx.storage.saveConfig({ activePresetId: preset.id });
    await resetShared(ctx, { sync: true, fork: true });
    return { ok: true, assetType: 'preset', presetId: preset.id, presetName: preset.name,
      promptCount: preset.prompts?.length || 0, ...(hasSpreset ? { hasSpreset: true } : {}) };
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
  const greetingPreview = cleanProseForWeChat(card.firstMessage || '', formatter).slice(0, 500);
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
    if (!scripts.length) {
      return reply('⚪ **全局正则脚本**\n\n暂无全局正则脚本，直接发送正则 `.json` 文件即可导入。');
    }
    const names = scripts.slice(0, 20).map((s, i) => `${i + 1}. ${(s.scriptName || '未命名').slice(0, 80)}`);
    const extra = scripts.length > 20 ? `\n\n另有 \`${scripts.length - 20}\` 个脚本未展示。` : '';
    return reply(`⚪ **全局正则脚本** · 共 \`${scripts.length}\` 个\n\n${names.join('\n')}${extra}`);
  }
  const preset = cmd === '/presets' || cmd === '/preset';
  const items = preset ? ctx.storage.listPresets() : ctx.storage.listLorebooks();
  const activeIds = cfg.activeLorebookIds || [];
  const label = preset ? '预设' : '外部世界书';
  if (cmd === '/presets' || cmd === '/lorebooks') {
    const header = preset ? `⚪ **预设列表** · 共 \`${items.length}\` 个` : `⚪ **外部世界书** · 共 \`${items.length}\` 本`;
    const usage = preset ? '使用 `/preset <序号|名称关键词|off>` 切换预设' : '使用 `/lorebook <序号|名称关键词|off>` 切换启用/停用';
    if (!items.length) {
      return reply(`${header}\n\n暂无${label}，直接发送 \`.json\` 文件即可导入。\n\n${usage}`);
    }
    const lines = items.map((item, i) => {
      const active = preset ? cfg.activePresetId === item.id : activeIds.includes(item.id);
      const namePart = active ? `**${item.name}**` : item.name;
      const countPart = preset ? '' : ` · \`${item.entries?.length || 0}\` 条词条`;
      const badge = active ? (preset ? ' `当前`' : ' `已启用`') : '';
      return `${i + 1}. ${namePart}${countPart}${badge}`;
    });
    return reply(`${header}\n\n${lines.join('\n')}\n\n${usage}`);
  }
  const selector = args.join(' ').trim();
  if (!selector) return reply(`⚪ **${label}用法**\n\n- \`${cmd} <序号|名称关键词|off>\``);
  let replyText;
  if (['off', 'none', 'clear'].includes(selector.toLowerCase())) {
    ctx.storage.saveConfig(preset ? { activePresetId: null } : { activeLorebookIds: [] });
    replyText = preset ? '🟢 **已关闭当前预设**' : '🟢 **已关闭全部外部世界书**';
  } else {
    const item = selectAsset(items, selector);
    if (!item) return reply(`🟡 **未找到唯一匹配的${label}**\n\n请用列表中的序号或更完整的名称。`);
    if (preset) {
      ctx.storage.saveConfig({ activePresetId: item.id });
      replyText = `🟢 **已激活预设** · **${item.name}**`;
    } else {
      const enabled = activeIds.includes(item.id);
      ctx.storage.saveConfig({ activeLorebookIds: enabled ? activeIds.filter(id => id !== item.id) : [...activeIds, item.id] });
      replyText = `🟢 **已${enabled ? '停用' : '启用'}外部世界书** · **${item.name}**`;
    }
  }
  await resetShared(ctx, { sync: true, fork: true });
  return { ...reply(replyText), resetAgySession: true };
}

function unwrapRecordedUserInput(rawUserMessage) {
  let s = String(rawUserMessage ?? '').trim();
  if (!s) return '';
  if (s.includes(WECHAT_RP_LAYOUT_GUIDE)) {
    s = s.replace(WECHAT_RP_LAYOUT_GUIDE, '').trim();
  }
  s = s.replace(/\n*\[微信端排版提示｜[\s\S]*$/, '').trim();
  const selectedMatch = /^([^\r\n]+)\r?\n【已选行动】([\s\S]*)$/.exec(s);
  if (selectedMatch) {
    const action = selectedMatch[2].trim();
    return action || selectedMatch[1].trim();
  }
  return s;
}

function resolveStoryJsonlPath(ctx, storyKey) {
  if (typeof ctx?.log?.filePath === 'function') {
    return ctx.log.filePath(storyKey);
  }
  if (typeof ctx?.log?.p === 'function') {
    return ctx.log.p(storyKey);
  }
  const safe = String(storyKey || 'default').replace(/[^a-zA-Z0-9_\-\u4e00-\u9fa5]/g, '_');
  return path.join(dataDir, 'stories', `${safe}.jsonl`);
}

function writeStoryTurnsAtomic(ctx, storyKey, turns) {
  const normalized = turns.map((t, i) => ({ ...t, index: i + 1 }));
  if (typeof ctx?.log?.replaceTurns === 'function') {
    return ctx.log.replaceTurns(storyKey, normalized);
  }
  const file = resolveStoryJsonlPath(ctx, storyKey);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const body = normalized.map(t => JSON.stringify(t)).join('\n') + (normalized.length ? '\n' : '');
  const nonce = `${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2, 7)}`;
  const tmp = `${file}.${nonce}.tmp`;
  fs.writeFileSync(tmp, body, 'utf8');
  fs.renameSync(tmp, file);
  return normalized;
}

function rollbackStoryTurns(ctx, storyKey, turns, steps) {
  const firstRemoved = turns[turns.length - steps];
  const hasUniqueTurnId = Boolean(
    firstRemoved?.turnId &&
    turns.filter(t => t?.turnId === firstRemoved.turnId).length === 1
  );
  if (typeof ctx?.log?.rollbackToTurn === 'function' && hasUniqueTurnId) {
    ctx.log.rollbackToTurn(storyKey, firstRemoved.turnId, false);
    return ctx.log.readTurns(storyKey);
  }
  const kept = turns.slice(0, turns.length - steps);
  writeStoryTurnsAtomic(ctx, storyKey, kept);
  return ctx.log.readTurns(storyKey);
}

async function syncSessionAfterRollback(ctx, remainingTurns) {
  const session = ctx.storage.getSession('default');
  if (remainingTurns.length > 0) {
    const lastRemaining = remainingTurns[remainingTurns.length - 1];
    const deps = await loadTurnRenderDeps(ctx);
    const hasLastStatData = Boolean(
      lastRemaining?.statData &&
      typeof lastRemaining.statData === 'object' &&
      !Array.isArray(lastRemaining.statData) &&
      (lastRemaining.statDataReplaced || Object.keys(lastRemaining.statData).length > 0)
    );
    session.statData = hasLastStatData
      ? JSON.parse(JSON.stringify(lastRemaining.statData))
      : {};
    session.state = {
      ...ctx.types.createDefaultState(),
      ...(lastRemaining?.statsSnapshot || {}),
    };
    session.latestOptions = lastRemaining?.userOnly
      ? []
      : extractWeChatOptions(lastRemaining, deps.formatter);
    session.turnCount = remainingTurns.length;
    session.directorTurnState = 'idle';
    session.lastCommittedMvuSignature = undefined;
    ctx.storage.saveSession(session);
    if (hasLastStatData) {
      await resetShared(ctx, { sync: false, fork: true });
    } else {
      await resetShared(ctx, { sync: true, fork: true });
      const postSync = ctx.storage.getSession('default');
      postSync.latestOptions = lastRemaining?.userOnly
        ? []
        : extractWeChatOptions(lastRemaining, deps.formatter);
      postSync.turnCount = remainingTurns.length;
      ctx.storage.saveSession(postSync);
    }
  } else {
    session.statData = {};
    session.state = ctx.types.createDefaultState();
    session.latestOptions = [];
    session.turnCount = 0;
    session.directorTurnState = 'idle';
    session.lastCommittedMvuSignature = undefined;
    ctx.storage.saveSession(session);
    await resetShared(ctx, { sync: true, fork: true });
  }
}

async function handleRollbackSlash(ctx, cfg, rawArg) {
  const arg = String(rawArg || '').trim();
  let steps = 1;
  if (arg) {
    if (!/^[1-9]\d*$/.test(arg)) {
      return {
        ok: true,
        handled: true,
        replyText: '🟡 **无法撤回**\n\n撤回步数必须为 `1`~`50` 之间的正整数（无参默认撤回 1 楼），例如 `/rollback` 或 `/rollback 3`。',
        resetAgySession: false,
      };
    }
    steps = Number(arg);
    if (!Number.isSafeInteger(steps) || steps < 1 || steps > 50) {
      return {
        ok: true,
        handled: true,
        replyText: '🟡 **无法撤回**\n\n单次最多支持撤回 `1`~`50` 楼，请输入 `1`~`50` 之间的正整数。',
        resetAgySession: false,
      };
    }
  }

  const { storyKey } = scope(cfg, ctx.resolveStoryKey);
  const turns = ctx.log.readTurns(storyKey);
  if (turns.length === 0) {
    return {
      ok: true,
      handled: true,
      replyText: '🟡 **无法撤回**\n\n当前存档暂无可撤回的楼层。',
      resetAgySession: false,
    };
  }
  if (steps > turns.length) {
    return {
      ok: true,
      handled: true,
      replyText: `🟡 **无法撤回**\n\n当前存档共有 #${turns.length} 楼，最多可撤回 ${turns.length} 步（输入 \`/rollback ${turns.length}\` 可撤回全部楼层）。`,
      resetAgySession: false,
    };
  }

  const firstRemoved = turns[turns.length - steps];
  const lastRemoved = turns[turns.length - 1];
  const firstIdx = firstRemoved?.index ?? (turns.length - steps + 1);
  const lastIdx = lastRemoved?.index ?? turns.length;

  const remainingTurns = rollbackStoryTurns(ctx, storyKey, turns, steps);
  await syncSessionAfterRollback(ctx, remainingTurns);

  const rangeText = steps === 1 || firstIdx === lastIdx
    ? `\`#${firstIdx}\``
    : `\`#${firstIdx}\` ~ \`#${lastIdx}\``;
  const currentFloorText = remainingTurns.length > 0
    ? `\`#${remainingTurns[remainingTurns.length - 1]?.index ?? remainingTurns.length}\``
    : '`#0`（开场白）';

  const lines = [
    `🟢 **已撤回 ${steps} 楼**`,
    '',
    `- 撤回楼层：${rangeText}`,
    `- 当前所在楼层：${currentFloorText}`,
  ];

  const cleanUserMsg = unwrapRecordedUserInput(firstRemoved?.userMessage);
  if (cleanUserMsg) {
    const quoted = quoteLines(cleanUserMsg);
    if (quoted) {
      lines.push('', '原输入参考（可直接复制修改）：', '', quoted);
    }
  }

  return {
    ok: true,
    handled: true,
    replyText: normalizeWhitespace(lines.join('\n')),
    resetAgySession: true,
  };
}

async function prepareRetry(ctx, payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return fail('INVALID_ARGUMENT');
  }
  if (payload.overrideInput !== undefined && payload.overrideInput !== null && typeof payload.overrideInput !== 'string') {
    return fail('INVALID_ARGUMENT');
  }
  const cfg = ctx.storage.getConfig();
  if (cfg.enabled !== true) {
    return {
      ok: false,
      code: 'RP_DISABLED',
      message: '仅在角色扮演模式（`/rp on`）下可用。',
    };
  }
  const card = cfg.activeCardId ? ctx.storage.getCard(cfg.activeCardId) : null;
  if (!cfg.activeCardId || !card) {
    return {
      ok: false,
      code: 'NO_ACTIVE_CARD',
      message: '当前未激活角色卡，请先发送角色卡 PNG/JSON 或使用 /cards 切换角色卡。',
      cardCount: ctx.storage.listCards().length,
    };
  }
  const { slotId, storyKey } = scope(cfg, ctx.resolveStoryKey);
  const turns = ctx.log.readTurns(storyKey);
  if (turns.length === 0) {
    return {
      ok: false,
      code: 'NO_TURN_TO_RETRY',
      message: '当前存档暂无可重试的楼层。',
    };
  }

  const removedTurn = JSON.parse(JSON.stringify(turns[turns.length - 1]));
  const previousSession = JSON.parse(JSON.stringify(ctx.storage.getSession('default') || {}));
  const overrideTrimmed = typeof payload.overrideInput === 'string' ? payload.overrideInput.trim() : '';
  const effectiveUserInput = overrideTrimmed || unwrapRecordedUserInput(removedTurn.userMessage);
  if (!effectiveUserInput) {
    return {
      ok: false,
      code: 'EMPTY_LAST_INPUT',
      message: '上一楼缺少原始用户输入，请使用 `/retry <新内容>` 指定请求。',
    };
  }

  const expectedTurnCount = turns.length - 1;
  const remainingTurns = rollbackStoryTurns(ctx, storyKey, turns, 1);
  await syncSessionAfterRollback(ctx, remainingTurns);

  return {
    ok: true,
    storyKey,
    slotId,
    expectedCardId: card.id,
    expectedTurnCount,
    effectiveUserInput,
    removedTurn,
    previousSession,
  };
}

async function restoreRetryTurn(ctx, payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return fail('INVALID_ARGUMENT');
  }
  const requestedStoryKey = typeof payload.storyKey === 'string' ? payload.storyKey.trim() : '';
  const expectedTurnCount = payload.expectedTurnCount;
  const removedTurn = payload.removedTurn;
  const previousSession = payload.previousSession;
  const expectedCardId = typeof payload.expectedCardId === 'string' ? payload.expectedCardId.trim() : '';

  if (
    !requestedStoryKey ||
    !Number.isInteger(expectedTurnCount) ||
    expectedTurnCount < 0 ||
    !removedTurn ||
    typeof removedTurn !== 'object' ||
    Array.isArray(removedTurn) ||
    (previousSession !== undefined && previousSession !== null && (typeof previousSession !== 'object' || Array.isArray(previousSession)))
  ) {
    return fail('INVALID_ARGUMENT');
  }

  const cfg = ctx.storage.getConfig();
  const scoped = scope(cfg, ctx.resolveStoryKey);
  if (
    cfg.enabled !== true ||
    scoped.storyKey !== requestedStoryKey ||
    (expectedCardId && cfg.activeCardId !== expectedCardId)
  ) {
    return {
      ok: false,
      code: 'STALE_RESTORE',
      message: '角色卡、存档或 RP 状态已变更，已跳过原楼层恢复。',
    };
  }

  const currentTurns = ctx.log.readTurns(scoped.storyKey);
  if (currentTurns.length !== expectedTurnCount) {
    return {
      ok: false,
      code: 'STALE_RESTORE',
      message: '当前存档楼层已发生变化，已跳过原楼层恢复。',
    };
  }

  const turnToRestore = {
    ...JSON.parse(JSON.stringify(removedTurn)),
    index: expectedTurnCount + 1,
  };
  const restoredTurns = [...currentTurns, turnToRestore];
  writeStoryTurnsAtomic(ctx, scoped.storyKey, restoredTurns);

  const hasPreviousSession = Boolean(
    previousSession &&
    typeof previousSession === 'object' &&
    !Array.isArray(previousSession) &&
    Object.keys(previousSession).length > 0
  );
  if (!hasPreviousSession) {
    await syncSessionAfterRollback(ctx, restoredTurns);
  } else {
    const restoredSession = JSON.parse(JSON.stringify(previousSession));
    if (
      (!restoredSession.statData || Object.keys(restoredSession.statData).length === 0) &&
      turnToRestore.statData &&
      typeof turnToRestore.statData === 'object' &&
      Object.keys(turnToRestore.statData).length > 0
    ) {
      restoredSession.statData = JSON.parse(JSON.stringify(turnToRestore.statData));
    }
    if (!restoredSession.state || typeof restoredSession.state !== 'object') {
      restoredSession.state = {
        ...ctx.types.createDefaultState(),
        ...(turnToRestore.statsSnapshot || {}),
      };
    }
    if (!Array.isArray(restoredSession.latestOptions) || restoredSession.latestOptions.length === 0) {
      const deps = await loadTurnRenderDeps(ctx);
      const extractedOpts = turnToRestore.userOnly
        ? []
        : extractWeChatOptions(turnToRestore, deps.formatter);
      if (!Array.isArray(restoredSession.latestOptions) || extractedOpts.length > 0) {
        restoredSession.latestOptions = extractedOpts;
      }
    }
    restoredSession.turnCount = expectedTurnCount + 1;
    ctx.storage.saveSession(restoredSession);
    await resetShared(ctx, { sync: false, fork: true });
  }

  return {
    ok: true,
    storyKey: scoped.storyKey,
    restoredTurnIndex: turnToRestore.index,
    turnCount: expectedTurnCount + 1,
  };
}

async function slash(ctx, text) {
  const local = await assetSlash(ctx, text);
  if (local) return local;
  const before = ctx.storage.getConfig();
  const trimmedText = text.trim();
  const firstToken = trimmedText.split(/\s+/)[0] || '';
  const slashCmd = firstToken.toLowerCase().replace(/@[^\s]+$/, '');
  if (slashCmd === '/rollback') {
    const rawArg = trimmedText.slice(firstToken.length).trim();
    return handleRollbackSlash(ctx, before, rawArg);
  }
  if (slashCmd === '/last') {
    const { storyKey } = scope(before, ctx.resolveStoryKey);
    const turns = ctx.log.readTurns(storyKey);
    const latest = turns.at(-1);
    if (!latest) {
      return { ok: true, handled: true, replyText: '⚪ **最新楼层**\n\n当前存档还没有已落笔的楼层。', resetAgySession: false };
    }
    const card = before.activeCardId ? ctx.storage.getCard(before.activeCardId) : null;
    const deps = await loadTurnRenderDeps(ctx);
    const rendered = formatWeChatTurnMessages({
      turn: latest,
      charName: card?.name,
      userName: before.userName,
      format: before.imBridge?.outputFormat,
      ...deps,
    });
    return {
      ok: true,
      handled: true,
      replyText: rendered.formattedText,
      formattedMessages: rendered.messages,
      resetAgySession: false,
    };
  }
  if (slashCmd === '/state') {
    const { storyKey } = scope(before, ctx.resolveStoryKey);
    const turns = ctx.log.readTurns(storyKey);
    const latest = turns.at(-1);
    if (latest) {
      const card = before.activeCardId ? ctx.storage.getCard(before.activeCardId) : null;
      const deps = await loadTurnRenderDeps(ctx);
      const statusBlocks = extractCustomStatusBlocksFromTurn(latest, deps.formatter);
      const fullCustomCard = parseCustomStatusToMarkdown(statusBlocks, { compact: false });
      if (fullCustomCard) {
        const session = ctx.storage.getSession('default');
        const statSource = (session?.statData && Object.keys(session.statData).length > 0)
          ? session.statData
          : latest.statData;
        const mvuBlock = buildWeChatMvuBlock(
          { ...latest, statData: statSource },
          { userName: before.userName, charName: card?.name, mvuFormatter: deps.mvuFormatter }
        );
        let extraState = mvuBlock;
        if (!extraState) {
          const snap = latest.statsSnapshot || session?.state;
          const hasMeaningfulBasic = snap && (
            Boolean(snap.timeOfDay?.trim()) ||
            Boolean(snap.location?.trim()) ||
            Boolean(snap.mood?.trim()) ||
            Boolean(snap.outfit?.trim()) ||
            (latest.statsSnapshot && typeof snap.affection === 'number' && Number.isFinite(snap.affection))
          );
          if (hasMeaningfulBasic) {
            extraState = buildBasicStatsLine({ statsSnapshot: snap });
          }
        }
        const replyText = normalizeWhitespace([fullCustomCard, extraState].filter(Boolean).join('\n\n---\n\n'));
        return {
          ok: true,
          handled: true,
          replyText,
          resetAgySession: false,
        };
      }
    }
  }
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
  const resetAgySession = handled && (before.activeCardId !== after.activeCardId ||
    JSON.stringify(before.activeChatSlots || {}) !== JSON.stringify(after.activeChatSlots || {}));
  if (resetAgySession) await resetShared(ctx, { sync: true, fork: true });
  return { ok: true, handled, replyText: normalizeSlashReply(slashCmd, captured.join('\n\n')), resetAgySession };
}

const MAX_STDIN_BYTES = 16 * 1024 * 1024;

async function readStdinJson() {
  const chunks = [];
  let totalBytes = 0;
  for await (const chunk of process.stdin) {
    const buf = typeof chunk === 'string' ? Buffer.from(chunk, 'utf8') : chunk;
    totalBytes += buf.length;
    if (totalBytes > MAX_STDIN_BYTES) {
      const err = new Error(`stdin payload exceeded ${MAX_STDIN_BYTES} bytes`);
      err.code = 'PAYLOAD_TOO_LARGE';
      throw err;
    }
    chunks.push(buf);
  }
  const raw = Buffer.concat(chunks).toString('utf8').replace(/^\uFEFF/, '').trim();
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function resolveSelectedGreeting(card, cfg, storyKey) {
  if (!card) return '';
  const allGreetings = [card.firstMessage, ...(Array.isArray(card.alternateGreetings) ? card.alternateGreetings : [])];
  const rawIdx = cfg?.activeGreetingIndices?.[storyKey] ?? 0;
  const idx = Number.isInteger(rawIdx)
    ? Math.max(0, Math.min(Math.max(0, allGreetings.length - 1), rawIdx))
    : 0;
  return String(allGreetings[idx] || card.firstMessage || '');
}

function collectActiveLorebooks(ctx, cfg, card, storyKey) {
  const books = [];
  if (card?.embeddedLorebook) books.push(card.embeddedLorebook);
  for (const id of cfg?.activeLorebookIds || []) {
    const book = ctx.storage.getLorebook(id);
    if (book) books.push(book);
  }
  if (typeof ctx.storage.getChatAnalysisLorebook === 'function') {
    const analysisBook = ctx.storage.getChatAnalysisLorebook(storyKey);
    if (analysisBook) books.push(analysisBook);
  }
  return books;
}

function initMvuStatDataIfEmpty({ session, allBooks, selectedGreeting, userName, charName, mvu }) {
  let statData = { ...(session?.statData ?? {}) };
  let initialized = false;
  if (Object.keys(statData).length === 0) {
    const initFromBooks = mvu.extractInitVarFromLorebooks(allBooks, userName, charName);
    const initFromGreeting = selectedGreeting
      ? mvu.extractInitVarFromText(selectedGreeting, userName, charName)
      : null;
    const baseInit = initFromBooks && initFromGreeting
      ? mvu.mergeInitVarDefaults(initFromBooks, initFromGreeting)
      : (initFromBooks ?? initFromGreeting);
    const initial = mvu.applyMvuUpdates(baseInit ?? {}, selectedGreeting || '', { userName, charName });
    statData = initial.statData;
    initialized = Boolean(baseInit) || initial.appliedCount > 0;
  }
  return { statData, initialized };
}

function resolveDirectPresetSlot(identifier, slots) {
  switch (identifier) {
    case 'worldInfoBefore': return slots.worldInfoBefore;
    case 'personaDescription': return slots.personaDescription;
    case 'charDescription': return slots.charDescription;
    case 'charPersonality': return slots.charPersonality;
    case 'scenario': return slots.scenario;
    case 'worldInfoAfter': return slots.worldInfoAfter;
    case 'dialogueExamples': return slots.dialogueExamples;
    default: return undefined;
  }
}

function compilePresetToMessages(preset, macroCtx, slots, { ejsRender, evaluateMacros, enablePostHistoryInjection = true }) {
  const beforeHistory = [];
  const depthBlocks = [];
  const afterHistory = [];
  let afterChatHistory = false;
  let seq = 0;

  const renderBlock = raw => {
    const afterEjs = ejsRender ? ejsRender(raw) : raw;
    return evaluateMacros(afterEjs, macroCtx).trim();
  };

  for (const item of preset.prompts || []) {
    if (!item || !item.enabled || item.unused) continue;
    const role = item.role === 'user' || item.role === 'assistant' ? item.role : 'system';
    if (item.marker) {
      if (item.identifier === 'chatHistory') {
        afterChatHistory = true;
        continue;
      }
      const slotValue = resolveDirectPresetSlot(item.identifier, slots);
      if (slotValue && slotValue.trim().length > 0) {
        const renderedSlot = renderBlock(slotValue);
        if (renderedSlot) {
          if (afterChatHistory) {
            if (enablePostHistoryInjection) afterHistory.push({ role, content: renderedSlot });
          } else {
            beforeHistory.push({ role, content: renderedSlot });
          }
        }
      }
      continue;
    }
    if (item.isSectionHeader) continue;
    const rendered = renderBlock(item.content || '');
    if (!rendered) continue;
    if (item.injectionPosition === 1) {
      if (enablePostHistoryInjection) {
        depthBlocks.push({
          role,
          content: rendered,
          depth: typeof item.injectionDepth === 'number' && Number.isFinite(item.injectionDepth) ? item.injectionDepth : 4,
          order: typeof item.injectionOrder === 'number' && Number.isFinite(item.injectionOrder) ? item.injectionOrder : 100,
          seq: seq++,
        });
      }
    } else if (afterChatHistory) {
      if (enablePostHistoryInjection) afterHistory.push({ role, content: rendered });
    } else {
      beforeHistory.push({ role, content: rendered });
    }
  }
  return { beforeHistory, depthBlocks, afterHistory };
}

function extractSamplingParams(preset) {
  const meta = preset?.samplingMeta;
  if (!meta || typeof meta !== 'object') return {};
  const sampling = {};
  const pickNum = (keys, { positiveOnly = false } = {}) => {
    for (const k of keys) {
      const v = meta[k];
      if (typeof v === 'number' && Number.isFinite(v) && (!positiveOnly || v > 0)) {
        return v;
      }
    }
    return undefined;
  };
  const temperature = pickNum(['temperature', 'temp_openai']);
  if (temperature !== undefined) sampling.temperature = temperature;
  const topP = pickNum(['top_p', 'top_p_openai']);
  if (topP !== undefined) sampling.topP = topP;
  const topK = pickNum(['top_k', 'top_k_openai'], { positiveOnly: true });
  if (topK !== undefined) sampling.topK = Math.floor(topK);
  const maxTokens = pickNum(['openai_max_tokens'], { positiveOnly: true });
  if (maxTokens !== undefined) sampling.maxTokens = Math.floor(maxTokens);
  const presencePenalty = pickNum(['presence_penalty', 'pres_pen_openai']);
  if (presencePenalty !== undefined) sampling.presencePenalty = presencePenalty;
  const frequencyPenalty = pickNum(['frequency_penalty', 'freq_pen_openai']);
  if (frequencyPenalty !== undefined) sampling.frequencyPenalty = frequencyPenalty;
  return sampling;
}

const SPRESET_MAX_BYTES = 8 * 1024 * 1024;
const SPRESET_VM_TIMEOUT_MS = 5000;
const SPRESET_MAX_OUTPUT_CHARS = 2 * 1024 * 1024;
const SPRESET_SAFE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const FRONTEND_HTML_WIDGET_REPLACE_RE = /<!doctype\s+html|<html\b|<style\b|<script\b|<iframe\b|<details\b/i;
const SPRESET_THINKING_TAG_RE = /<(think_nya|report_nya)(~?)(?:\s[^>]*)?>([\s\S]*?)<\/\1\2>(?:\s*<!--\s*<\/think>\s*-->)?/gi;
const SPRESET_GAME_WRAPPER_RE = /<\/?game(?:\s[^>]*)?>/gi;
const SPRESET_THINK_END_COMMENT_RE = /<!--\s*<\/think>\s*-->/gi;

function sanitizeSpresetId(presetId) {
  if (typeof presetId !== 'string') return null;
  const trimmed = presetId.trim();
  if (!trimmed || trimmed.includes('..') || trimmed.includes('/') || trimmed.includes('\\') || trimmed.includes('\0')) {
    return null;
  }
  if (!SPRESET_SAFE_ID_RE.test(trimmed)) return null;
  return trimmed;
}

function resolveSpresetFilePath(baseDataDir, presetId) {
  if (!baseDataDir || typeof baseDataDir !== 'string') return null;
  const safeId = sanitizeSpresetId(presetId);
  if (!safeId) return null;
  const spresetDir = path.resolve(baseDataDir, 'spreset');
  const filePath = path.resolve(spresetDir, `${safeId}.json`);
  if (!filePath.startsWith(spresetDir + path.sep)) return null;
  return { spresetDir, filePath, safeId };
}

function saveSpresetExtension(baseDataDir, presetId, spresetObj) {
  if (!spresetObj || typeof spresetObj !== 'object' || Array.isArray(spresetObj)) return false;
  const target = resolveSpresetFilePath(baseDataDir, presetId);
  if (!target) {
    console.error('[tavern-bridge-cli] refused to save SPreset with unsafe presetId');
    return false;
  }
  let serialized;
  try {
    serialized = JSON.stringify(spresetObj);
  } catch (err) {
    console.error('[tavern-bridge-cli] failed to serialize SPreset:', err instanceof Error ? err.message : String(err));
    return false;
  }
  if (Buffer.byteLength(serialized, 'utf8') > SPRESET_MAX_BYTES) {
    console.error('[tavern-bridge-cli] SPreset payload exceeds size limit, skipping save');
    return false;
  }
  try {
    fs.mkdirSync(target.spresetDir, { recursive: true });
    fs.writeFileSync(target.filePath, serialized, { encoding: 'utf8', mode: 0o600 });
    return true;
  } catch (err) {
    console.error('[tavern-bridge-cli] failed to write SPreset file:', err instanceof Error ? err.message : String(err));
    return false;
  }
}

function loadActiveSpreset(baseDataDir, presetId) {
  const target = resolveSpresetFilePath(baseDataDir, presetId);
  if (!target) return null;
  try {
    if (!fs.existsSync(target.filePath)) return null;
    const stat = fs.statSync(target.filePath);
    if (!stat.isFile() || stat.size > SPRESET_MAX_BYTES) {
      console.error('[tavern-bridge-cli] SPreset file invalid or exceeds size limit, ignoring');
      return null;
    }
    const parsed = JSON.parse(fs.readFileSync(target.filePath, 'utf8'));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    return parsed;
  } catch (err) {
    console.error('[tavern-bridge-cli] failed to load SPreset:', err instanceof Error ? err.message : String(err));
    return null;
  }
}

function isUnsafeSpresetJsEnabled() {
  return process.env.WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS === '1';
}

function createSpresetVmContext({ chatId = 'default', chat = [], chatMetadata = {}, substituteParams } = {}) {
  const vmCtx = vm.createContext(Object.create(null), {
    name: 'spreset-sandbox',
    codeGeneration: { strings: false, wasm: false },
    microtaskMode: 'afterEvaluate',
  });
  const initPayload = {
    chatId: String(chatId || 'default'),
    chat: Array.isArray(chat) ? chat : [],
    chatMetadata: (chatMetadata && typeof chatMetadata === 'object' && !Array.isArray(chatMetadata))
      ? chatMetadata
      : {},
  };
  vmCtx.__spresetInitJson = JSON.stringify(initPayload);
  if (typeof substituteParams === 'function') {
    const hostSub = s => {
      if (typeof s !== 'string') return '';
      try {
        return String(substituteParams(s) ?? '');
      } catch {
        return s;
      }
    };
    Object.setPrototypeOf(hostSub, null);
    vmCtx.__spresetHostSub = hostSub;
  }
  try {
    const shimBootstrap = `(function() {
      const __init = JSON.parse(this.__spresetInitJson);
      delete this.__spresetInitJson;
      const __hostSub = typeof this.__spresetHostSub === 'function' ? this.__spresetHostSub : null;
      delete this.__spresetHostSub;

      const storageMap = new Map();
      const localStorage = {
        getItem(key) { const k = String(key); return storageMap.has(k) ? storageMap.get(k) : null; },
        setItem(key, val) { storageMap.set(String(key), String(val)); },
        removeItem(key) { storageMap.delete(String(key)); },
        clear() { storageMap.clear(); },
        key(idx) { return Array.from(storageMap.keys())[Number(idx)] ?? null; },
        get length() { return storageMap.size; },
      };

      const safeChatId = String(__init.chatId || 'default');
      const stContext = {
        chatId: safeChatId,
        getCurrentChatId() { return safeChatId; },
        chat: Array.isArray(__init.chat) ? __init.chat : [],
        chatMetadata: (__init.chatMetadata && typeof __init.chatMetadata === 'object') ? __init.chatMetadata : {},
        characterId: 0,
        extensionSettings: {},
        extensionPrompts: {},
        powerUserSettings: {},
        chatCompletionSettings: {},
        substituteParams(s) {
          const str = String(s ?? '');
          return __hostSub ? String(__hostSub(str) ?? '') : str;
        },
        saveMetadataDebounced() {},
      };

      class CustomEvent {
        constructor(type, init = {}) {
          this.type = String(type ?? '');
          this.detail = (init && typeof init === 'object') ? (init.detail ?? null) : null;
        }
      }
      function dispatchEvent() { return true; }

      const __logs = [];
      const pushLog = (level, args) => {
        if (__logs.length >= 50) return;
        try {
          const line = args.map(a => typeof a === 'string' ? a : JSON.stringify(a)).join(' ').slice(0, 500);
          __logs.push('[' + level + '] ' + line);
        } catch { /* ignore unserializable log args */ }
      };
      const safeConsole = {
        log(...args) { pushLog('log', args); },
        info(...args) { pushLog('info', args); },
        warn(...args) { pushLog('warn', args); },
        error(...args) { pushLog('error', args); },
        debug(...args) { pushLog('debug', args); },
      };

      const SillyTavern = { getContext() { return stContext; } };
      const win = Object.create(null);
      win.localStorage = localStorage;
      win.SillyTavern = SillyTavern;
      win.CustomEvent = CustomEvent;
      win.dispatchEvent = dispatchEvent;
      win.console = safeConsole;
      win.window = win;
      win.top = win;
      win.parent = win;
      win.self = win;

      this.window = win;
      this.self = win;
      this.top = win;
      this.parent = win;
      this.localStorage = localStorage;
      this.SillyTavern = SillyTavern;
      this.CustomEvent = CustomEvent;
      this.dispatchEvent = dispatchEvent;
      this.console = safeConsole;
    }).call(globalThis);`;
    vm.runInContext(shimBootstrap, vmCtx, {
      filename: 'spreset-shim-init.js',
      timeout: SPRESET_VM_TIMEOUT_MS,
      breakOnSigint: true,
    });
  } finally {
    delete vmCtx.__spresetInitJson;
    delete vmCtx.__spresetHostSub;
  }
  return vmCtx;
}

function safeVmErrorMessage(err) {
  if (typeof err === 'string') return err;
  if (err && typeof err === 'object' && !types.isProxy(err) && types.isNativeError(err)) {
    const desc = Object.getOwnPropertyDescriptor(err, 'message');
    if (desc && 'value' in desc && typeof desc.value === 'string') {
      return desc.value;
    }
  }
  return 'SPRESET_SCRIPT_ERROR';
}

function captureSpresetIntrinsics(vmCtx) {
  return vm.runInContext(
    '({ jsonStringify: JSON.stringify, jsonParse: JSON.parse, typeError: TypeError, error: Error })',
    vmCtx,
    { filename: 'spreset-capture.js', timeout: SPRESET_VM_TIMEOUT_MS, breakOnSigint: true }
  );
}

function runSpresetStage2(vmCtx, intrinsics, targetFn, inputJson, filename, requireObject) {
  const suffix = crypto.randomBytes(8).toString('hex');
  const kFn = `__spresetS2Fn_${suffix}`;
  const kInputJson = `__spresetS2InputJson_${suffix}`;
  const kJsonStringify = `__spresetS2JsonStringify_${suffix}`;
  const kJsonParse = `__spresetS2JsonParse_${suffix}`;
  const kTypeError = `__spresetS2TypeError_${suffix}`;
  const kError = `__spresetS2Error_${suffix}`;
  const kRequireObject = `__spresetS2RequireObject_${suffix}`;
  const props = {
    [kFn]: targetFn,
    [kInputJson]: inputJson,
    [kJsonStringify]: intrinsics.jsonStringify,
    [kJsonParse]: intrinsics.jsonParse,
    [kTypeError]: intrinsics.typeError,
    [kError]: intrinsics.error,
    [kRequireObject]: requireObject ? '1' : '0',
  };
  const keys = Object.keys(props);
  try {
    for (const k of keys) {
      Object.defineProperty(vmCtx, k, {
        value: props[k],
        writable: false,
        configurable: true,
        enumerable: false,
      });
    }
    const stage2Code = `(function(__g) {
      const __fn = __g[${JSON.stringify(kFn)}];
      const __inputJson = __g[${JSON.stringify(kInputJson)}];
      const __jsonStringify = __g[${JSON.stringify(kJsonStringify)}];
      const __jsonParse = __g[${JSON.stringify(kJsonParse)}];
      const __TypeError = __g[${JSON.stringify(kTypeError)}];
      const __Error = __g[${JSON.stringify(kError)}];
      const __reqObj = __g[${JSON.stringify(kRequireObject)}] === '1';
      delete __g[${JSON.stringify(kFn)}];
      delete __g[${JSON.stringify(kInputJson)}];
      delete __g[${JSON.stringify(kJsonStringify)}];
      delete __g[${JSON.stringify(kJsonParse)}];
      delete __g[${JSON.stringify(kTypeError)}];
      delete __g[${JSON.stringify(kError)}];
      delete __g[${JSON.stringify(kRequireObject)}];
      try {
        if (typeof __fn !== 'function') {
          return 'E:SPreset script did not evaluate to a function';
        }
        const __res = __inputJson === undefined ? __fn() : __fn(__jsonParse(__inputJson));
        if (__res === undefined) return 'U';
        if (typeof __res === 'function') return 'E:SPRESET_FUNCTION_RETURN_FORBIDDEN';
        if (__res !== null && typeof __res === 'object' && typeof __res.then === 'function') {
          return 'E:SPRESET_THENABLE_FORBIDDEN';
        }
        if (__reqObj && (!__res || typeof __res !== 'object')) return 'U';
        const __out = __jsonStringify(__res);
        if (__out === undefined) return 'U';
        if (typeof __out !== 'string') return 'E:SPRESET_INVALID_OUTPUT';
        return 'O:' + __out;
      } catch (e) {
        if (typeof e === 'string') return 'E:' + e;
        try {
          if ((e instanceof __TypeError || e instanceof __Error) && typeof e.message === 'string') {
            return 'E:' + e.message;
          }
        } catch { /* ignore hostile error getter */ }
        return 'E:SPRESET_SCRIPT_ERROR';
      }
    })(this)`;
    const tagged = vm.runInContext(stage2Code, vmCtx, {
      filename,
      timeout: SPRESET_VM_TIMEOUT_MS,
      breakOnSigint: true,
    });
    if (typeof tagged !== 'string') {
      throw new Error('SPRESET_INVALID_OUTPUT');
    }
    if (tagged === 'U') return undefined;
    if (tagged.startsWith('E:')) {
      throw new Error(tagged.slice(2) || 'SPRESET_SCRIPT_ERROR');
    }
    if (tagged.startsWith('O:')) {
      return tagged.slice(2);
    }
    throw new Error('SPRESET_INVALID_OUTPUT');
  } finally {
    for (const k of keys) {
      try { delete vmCtx[k]; } catch { /* ignore */ }
    }
  }
}

async function invokeSpresetScript(scriptSource, inputArg, vmOpts, filename) {
  if (!isUnsafeSpresetJsEnabled()) {
    console.error('[tavern-bridge-cli] SPreset JS disabled (set WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS=1 to enable):', filename);
    return { ok: false, skipped: true, error: 'SPRESET_JS_DISABLED' };
  }
  const src = String(scriptSource || '').trim().replace(/;+\s*$/, '');
  if (!src) return { ok: false, error: 'EMPTY_SCRIPT' };
  const vmCtx = createSpresetVmContext(vmOpts);
  const intrinsics = captureSpresetIntrinsics(vmCtx);
  const inputJson = JSON.stringify(inputArg);
  let userFn;
  try {
    // Stage 1: evaluate user source strictly alone — no validation logic in the same expression.
    userFn = vm.runInContext(`(\n${src}\n)`, vmCtx, {
      filename,
      timeout: SPRESET_VM_TIMEOUT_MS,
      breakOnSigint: true,
    });
  } catch (err) {
    throw new Error(safeVmErrorMessage(err));
  }
  // Stage 2: fixed read-only invocation/validation/JSON serialization using pre-captured intrinsics.
  const outJson = runSpresetStage2(vmCtx, intrinsics, userFn, inputJson, `${filename}:verify`, false);
  if (outJson === undefined) return { ok: true, value: undefined };
  if (typeof outJson !== 'string') {
    throw new Error('SPRESET_INVALID_OUTPUT');
  }
  if (outJson.length > SPRESET_MAX_OUTPUT_CHARS) {
    throw new Error('SPRESET_OUTPUT_TOO_LARGE');
  }
  return { ok: true, value: JSON.parse(outJson) };
}

function collectSpresetPromptRegexScripts(spreset, existingScripts = []) {
  const rawList = spreset?.RegexBinding?.regexes;
  if (!Array.isArray(rawList) || rawList.length === 0) return [];
  const seen = new Set(
    (existingScripts || []).map(r => `${r?.findRegex ?? ''}\0${r?.replaceString ?? ''}\0${r?.minDepth ?? ''}\0${r?.maxDepth ?? ''}`)
  );
  const out = [];
  for (const r of rawList) {
    if (!r || typeof r !== 'object' || Array.isArray(r)) continue;
    if (r.disabled || r.promptOnly !== true) continue;
    if (typeof r.findRegex !== 'string' || !r.findRegex.trim()) continue;
    const key = `${r.findRegex}\0${r.replaceString ?? ''}\0${r.minDepth ?? ''}\0${r.maxDepth ?? ''}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({
      id: r.id || r.scriptName || `spreset-rx-${out.length}`,
      scriptName: String(r.scriptName || ''),
      findRegex: r.findRegex,
      replaceString: String(r.replaceString ?? ''),
      trimStrings: Array.isArray(r.trimStrings) ? r.trimStrings : [],
      placement: Array.isArray(r.placement) ? r.placement : [2],
      disabled: false,
      markdownOnly: false,
      promptOnly: true,
      substituteRegex: typeof r.substituteRegex === 'number' ? r.substituteRegex : 0,
      minDepth: typeof r.minDepth === 'number' ? r.minDepth : null,
      maxDepth: typeof r.maxDepth === 'number' ? r.maxDepth : null,
    });
  }
  return out;
}

function resolveSpresetTools(spreset, vmOpts) {
  const bindings = spreset?.ToolBindings;
  if (!bindings || typeof bindings !== 'object') return [];
  const entries = Array.isArray(bindings) ? bindings : Object.values(bindings);
  const tools = [];
  const seenNames = new Set();
  for (const entry of entries) {
    if (!entry || typeof entry !== 'object' || entry.enabled === false) continue;
    let def = null;
    if (typeof entry.code === 'string' && entry.code.trim()) {
      if (!isUnsafeSpresetJsEnabled()) {
        console.error('[tavern-bridge-cli] SPreset ToolBinding code skipped (set WECHATBRIDGE_ALLOW_UNSAFE_SPRESET_JS=1 to enable)');
        continue;
      }
      try {
        const vmCtx = createSpresetVmContext(vmOpts);
        const intrinsics = captureSpresetIntrinsics(vmCtx);
        // Stage 1: define tool factory function in isolation (no validation or serialization in same script).
        const toolFn = vm.runInContext(`(\nfunction() {\n${entry.code}\n}\n)`, vmCtx, {
          filename: 'spreset-tool-binding.js',
          timeout: SPRESET_VM_TIMEOUT_MS,
          breakOnSigint: true,
        });
        // Stage 2: invoke and validate in a fixed read-only script using pre-captured intrinsics.
        const outJson = runSpresetStage2(vmCtx, intrinsics, toolFn, undefined, 'spreset-tool-binding.js:verify', true);
        if (typeof outJson === 'string') {
          if (outJson.length <= SPRESET_MAX_OUTPUT_CHARS) {
            def = JSON.parse(outJson);
          } else {
            console.error('[tavern-bridge-cli] SPreset ToolBinding output exceeds size limit, ignoring');
          }
        }
      } catch (err) {
        console.error('[tavern-bridge-cli] SPreset ToolBinding eval error:', safeVmErrorMessage(err));
      }
    } else if (entry.form && typeof entry.form === 'object' && typeof entry.form.name === 'string') {
      const properties = {};
      const required = [];
      for (const param of Array.isArray(entry.form.parameters) ? entry.form.parameters : []) {
        if (!param || typeof param.name !== 'string' || !param.name.trim()) continue;
        properties[param.name] = {
          type: typeof param.type === 'string' ? param.type : 'string',
          ...(typeof param.description === 'string' ? { description: param.description } : {}),
        };
        if (param.required) required.push(param.name);
      }
      def = {
        name: entry.form.name,
        description: typeof entry.form.description === 'string' ? entry.form.description : '',
        parameters: { type: 'object', properties, ...(required.length ? { required } : {}) },
      };
    }
    const name = typeof def?.name === 'string' ? def.name.trim() : '';
    if (!name || seenNames.has(name)) continue;
    seenNames.add(name);
    const parameters = (def.parameters && typeof def.parameters === 'object' && !Array.isArray(def.parameters))
      ? def.parameters
      : { type: 'object', properties: {} };
    tools.push({
      type: 'function',
      function: {
        name,
        description: typeof def.description === 'string' ? def.description : '',
        parameters,
      },
    });
  }
  return tools;
}

function applySpresetChatSquash(messages, squashCfg) {
  if (!Array.isArray(messages) || messages.length === 0 || !squashCfg || squashCfg.enabled !== true) {
    return { messages, stop: undefined };
  }
  const wrapMsg = m => {
    const content = typeof m.content === 'string' ? m.content : '';
    if (m.role === 'user') {
      return `${squashCfg.user_prefix || ''}${content}${squashCfg.user_suffix || ''}`;
    }
    if (m.role === 'assistant') {
      return `${squashCfg.char_prefix || ''}${content}${squashCfg.char_suffix || ''}`;
    }
    return `${squashCfg.prefix_system || ''}${content}${squashCfg.suffix_system || ''}`;
  };
  const targetRole = squashCfg.role === 'user' || squashCfg.role === 'assistant' ? squashCfg.role : 'system';
  const separator = squashCfg.enable_squashed_separator && typeof squashCfg.squashed_separator_string === 'string'
    ? `\n${squashCfg.squashed_separator_string}\n`
    : '\n\n';
  let squashedMessages;
  if (squashCfg.separate_chat_history) {
    const sysParts = [];
    const chatParts = [];
    for (const m of messages) {
      if (m.role === 'system') sysParts.push(wrapMsg(m));
      else chatParts.push(wrapMsg(m));
    }
    squashedMessages = [];
    if (sysParts.length > 0) squashedMessages.push({ role: 'system', content: sysParts.join('\n\n') });
    if (chatParts.length > 0) squashedMessages.push({ role: targetRole, content: chatParts.join(separator) });
  } else {
    const merged = messages.map(wrapMsg).filter(Boolean).join(separator);
    squashedMessages = merged ? [{ role: targetRole, content: merged }] : [];
  }
  let stop;
  if (squashCfg.enable_stop_string && typeof squashCfg.stop_string === 'string' && squashCfg.stop_string.trim()) {
    try {
      const parsed = JSON.parse(squashCfg.stop_string);
      if (Array.isArray(parsed)) {
        const list = parsed.filter(x => typeof x === 'string' && x.length > 0);
        if (list.length > 0) stop = list;
      }
    } catch { /* ignore invalid stop_string JSON */ }
  }
  return { messages: squashedMessages, stop };
}

function samplingToOpenAiFields(sampling) {
  if (!sampling || typeof sampling !== 'object') return {};
  const out = {};
  if (sampling.temperature !== undefined) out.temperature = sampling.temperature;
  if (sampling.topP !== undefined) out.top_p = sampling.topP;
  if (sampling.maxTokens !== undefined) out.max_tokens = sampling.maxTokens;
  if (sampling.presencePenalty !== undefined) out.presence_penalty = sampling.presencePenalty;
  if (sampling.frequencyPenalty !== undefined) out.frequency_penalty = sampling.frequencyPenalty;
  return out;
}

function extractSpresetThinkingAndUnwrapGame(input) {
  if (!input || typeof input !== 'string') return { thinking: [], cleaned: '' };
  const thinking = [];
  SPRESET_THINKING_TAG_RE.lastIndex = 0;
  let cleaned = input.replace(SPRESET_THINKING_TAG_RE, (_full, _tag, _tilde, inner) => {
    const decoded = String(inner ?? '')
      .replace(/&lt;/g, '<')
      .replace(/&gt;/g, '>')
      .trim();
    if (decoded) thinking.push(decoded);
    return '';
  });
  cleaned = cleaned.replace(SPRESET_THINK_END_COMMENT_RE, '');
  cleaned = cleaned.replace(SPRESET_GAME_WRAPPER_RE, '');
  return { thinking, cleaned: normalizeWhitespace(cleaned) };
}

function sanitizeAiHistoryForDirectPrompt(narrative, regexScripts, depth, macroCtx, { memoryEngine, regexEngine }) {
  let text = memoryEngine.stripMemorySummaryTags(String(narrative || ''));
  if (regexScripts.length > 0) {
    text = regexEngine.applyRegexScripts(text, regexScripts, {
      placement: 2,
      target: 'prompt',
      depth,
      macroCtx,
    });
  }
  return stripStatusBlocksForWeChat(regexEngine.stripPromptOptionBlocks(text)).trim();
}

async function assembleDirectMessages(ctx, payload) {
  if (!payload || typeof payload !== 'object') return fail('INVALID_ARGUMENT');
  const cfg = ctx.storage.getConfig();
  const card = cfg.activeCardId ? ctx.storage.getCard(cfg.activeCardId) : null;
  if (!cfg.activeCardId || !card) {
    return {
      ok: false,
      code: 'NO_ACTIVE_CARD',
      message: '当前未激活角色卡，请先发送角色卡 PNG/JSON 或使用 /cards 切换角色卡。',
      cardCount: ctx.storage.listCards().length,
    };
  }

  const [
    storyInputMod,
    loreMod,
    regexEngine,
    ejsEngine,
    macroEngine,
    mvu,
    memoryEngine,
    bopomofoMod,
    presetParser,
    promptAssembler,
    storyLogMod,
  ] = await Promise.all([
    load('core/story-input'),
    load('core/lorebook-engine'),
    load('core/regex-engine'),
    load('core/ejs-engine'),
    load('core/macro-engine'),
    load('core/mvu-engine'),
    load('core/memory-engine'),
    load('core/bopomofo-filter'),
    load('core/preset-parser'),
    load('core/prompt-assembler'),
    load('core/story-log'),
  ]);

  const { slotId, storyKey } = scope(cfg, ctx.resolveStoryKey);
  const preset = cfg.activePresetId ? ctx.storage.getPreset(cfg.activePresetId) : null;
  const allBooks = collectActiveLorebooks(ctx, cfg, card, storyKey);
  const turns = ctx.log.readTurns(storyKey);
  const session = ctx.storage.getSession('default');
  const userName = cfg.userName || 'User';
  const selectedGreeting = resolveSelectedGreeting(card, cfg, storyKey);

  const { statData, initialized } = initMvuStatDataIfEmpty({
    session,
    allBooks,
    selectedGreeting,
    userName,
    charName: card.name,
    mvu,
  });
  if (initialized) {
    session.statData = statData;
    ctx.storage.saveSession(session);
  }

  const rawUserInput = typeof payload.userInput === 'string' ? payload.userInput : '';
  const turnsForInput = turns.length > 0 && !turns.at(-1)?.userOnly
    ? [...turns.slice(0, -1), { ...turns.at(-1), options: extractWeChatOptions(turns.at(-1)) }]
    : turns;
  const builtStoryInput = storyInputMod.buildStoryInput(
    turnsForInput,
    rawUserInput,
    cfg,
    card,
    storyKey
  );
  let resolvedUserInput = builtStoryInput.userInput;
  const { history, scanMessages } = builtStoryInput;
  if (/^[1-9]\d?$/.test(resolvedUserInput.trim())) {
    const choiceIdx = Number(resolvedUserInput.trim()) - 1;
    const latestChoices = extractSelectableOptionsForPreTurn(turns, card, cfg);
    if (choiceIdx >= 0 && choiceIdx < latestChoices.length) {
      resolvedUserInput = latestChoices[choiceIdx];
    }
  }
  const trimmedUserInput = resolvedUserInput.trim();

  const needsEjs = (typeof ejsEngine.hasEjsInAssets === 'function' && ejsEngine.hasEjsInAssets(card, preset, allBooks))
    || (typeof ejsEngine.hasEjsTemplate === 'function' && (
      ejsEngine.hasEjsTemplate(cfg.userPersona) || ejsEngine.hasEjsTemplate(cfg.authorsNote)
    ));
  if (needsEjs && typeof ejsEngine.initEjsSandbox === 'function') {
    await ejsEngine.initEjsSandbox();
  }

  const lastTurnNarrative = history.at(-1)?.narrative || selectedGreeting || '';
  const macroCtx = {
    char: card.name,
    user: userName,
    persona: cfg.userPersona,
    scenario: card.scenario,
    vars: { ...(session.variables || {}) },
    statData,
    lastUserMessage: trimmedUserInput || undefined,
    lastCharMessage: lastTurnNarrative || undefined,
    lastMessage: trimmedUserInput || lastTurnNarrative || undefined,
    lastMessageId: turns.length + 1,
    original: card.postHistoryInstructions,
  };
  const ejsRender = raw => ejsEngine.renderEjsTemplate(raw, {
    statData,
    vars: macroCtx.vars,
    card,
    lorebooks: allBooks,
    userName,
  });
  const renderText = raw => macroEngine.evaluateMacros(ejsRender(raw), macroCtx);

  const scan = loreMod.scanLorebooks(allBooks, {
    recentMessages: scanMessages,
    currentTurn: Math.max(1, turns.length + 1),
    cooldownTurns: cfg.cooldownTurns ?? 0,
    injectedLorebookTurns: {},
  });
  const allActiveLore = [...scan.constantBefore, ...scan.constantAfter, ...scan.triggered];
  const beforeCharLore = allActiveLore
    .filter(x => x.entry.position === 'before_char')
    .sort((a, b) => a.entry.order - b.entry.order);
  const afterCharLore = allActiveLore
    .filter(x => x.entry.position === 'after_char')
    .sort((a, b) => a.entry.order - b.entry.order);
  const inChatLore = allActiveLore.filter(x => x.entry.position === 'in_chat');

  const renderEntryEjs = content => (content.includes('<%') ? ejsRender(content) : content);
  const rawWiBefore = beforeCharLore.map(x => renderEntryEjs(x.entry.content)).filter(s => s.trim()).join('\n');
  const rawWiAfter = afterCharLore.map(x => renderEntryEjs(x.entry.content)).filter(s => s.trim()).join('\n');
  const rawSlots = {
    worldInfoBefore: rawWiBefore,
    personaDescription: cfg.userPersona,
    charDescription: card.description,
    charPersonality: card.personality,
    scenario: card.scenario,
    worldInfoAfter: rawWiAfter,
    dialogueExamples: card.messageExample,
  };

  const spreset = preset ? loadActiveSpreset(dataDir, preset.id) : null;
  const hasSpreset = Boolean(spreset);
  const baseRegexScripts = regexEngine.resolveRegexScripts(
    ctx.storage.getGlobalRegexScripts(),
    preset,
    card
  );
  const spresetPromptRegexScripts = spreset
    ? collectSpresetPromptRegexScripts(spreset, baseRegexScripts)
    : [];
  const effectiveRegexScripts = spresetPromptRegexScripts.length > 0
    ? [...baseRegexScripts, ...spresetPromptRegexScripts]
    : baseRegexScripts;

  const enablePostHistoryInjection = cfg.enablePostHistoryInjection !== false;
  let beforeHistory = [];
  let afterHistory = [];
  const allDepthBlocks = [];
  let depthSeq = 0;

  if (preset) {
    const compiled = compilePresetToMessages(preset, macroCtx, rawSlots, {
      ejsRender,
      evaluateMacros: macroEngine.evaluateMacros,
      enablePostHistoryInjection,
    });
    beforeHistory = compiled.beforeHistory;
    afterHistory = compiled.afterHistory;
    for (const blk of compiled.depthBlocks) {
      allDepthBlocks.push({ ...blk, seq: depthSeq++ });
    }
  } else {
    const pushSys = text => {
      const cleaned = String(text || '').trim();
      if (cleaned) beforeHistory.push({ role: 'system', content: cleaned });
    };
    const wiBefore = renderText(rawWiBefore).trim();
    const wiAfter = renderText(rawWiAfter).trim();
    const charDesc = renderText(card.description || '').trim();
    const charPers = renderText(card.personality || '').trim();
    const scen = renderText(card.scenario || '').trim();
    const ex = renderText(card.messageExample || '').trim();
    if (wiBefore) pushSys(`[World Info]\n${wiBefore}`);
    if (card.systemPrompt) pushSys(renderText(card.systemPrompt));
    if (charDesc) pushSys(`[Character: ${card.name}]\n${charDesc}`);
    if (charPers) pushSys(`[Personality]\n${charPers}`);
    if (scen) pushSys(`[Scenario]\n${scen}`);
    if (cfg.userPersona) pushSys(`[User Persona: ${userName}]\n${renderText(cfg.userPersona).trim()}`);
    if (wiAfter) pushSys(`[Additional World Info]\n${wiAfter}`);
    if (ex) pushSys(`[Dialogue Examples]\n${ex}`);
    if (enablePostHistoryInjection && card.postHistoryInstructions?.trim()) {
      const postText = renderText(card.postHistoryInstructions).trim();
      if (postText) afterHistory.push({ role: 'system', content: postText });
    }
  }

  for (const item of inChatLore) {
    const rendered = renderText(item.entry.content).trim();
    if (!rendered) continue;
    allDepthBlocks.push({
      role: item.entry.role === 'user' || item.entry.role === 'assistant' ? item.entry.role : 'system',
      content: rendered,
      depth: typeof item.entry.depth === 'number' && Number.isFinite(item.entry.depth) ? item.entry.depth : 0,
      order: typeof item.entry.order === 'number' && Number.isFinite(item.entry.order) ? item.entry.order : 100,
      seq: depthSeq++,
    });
  }

  // Assemble chatMessages: Turn #0 greeting + history (with optional memoryPlugin) + current userInput
  const chatMessages = [];
  const depthOffset = trimmedUserInput ? 1 : 0;
  const greetingDepth = storyLogMod.countHistoryMessages(history) + depthOffset;
  if (selectedGreeting) {
    const renderedGreeting = renderText(selectedGreeting);
    const cleanedGreetingBase = memoryEngine.stripMemorySummaryTags(
      regexEngine.stripInitVarBlocks(mvu.splitMvuNarrative(renderedGreeting).cleanedText)
    );
    const regexCleanedGreeting = effectiveRegexScripts.length > 0
      ? regexEngine.applyRegexScripts(cleanedGreetingBase, effectiveRegexScripts, {
          placement: 2,
          target: 'prompt',
          depth: greetingDepth,
          macroCtx,
        })
      : cleanedGreetingBase;
    const sanitizedGreeting = stripStatusBlocksForWeChat(
      regexEngine.stripPromptOptionBlocks(regexCleanedGreeting)
    ).trim();
    if (sanitizedGreeting) {
      chatMessages.push({ role: 'assistant', content: sanitizedGreeting });
    }
  }

  const maxContextTokens = 150_000;
  const maxContextBytes = 480_000;
  const memCfg = memoryEngine.resolveMemoryPluginConfig(cfg.memoryPlugin);
  const turnMacroCtx = turn => ({
    char: card.name,
    user: turn.userName || userName,
    persona: '',
    scenario: '',
    vars: {},
  });

  if (history.length > 0) {
    let usedTokens = 0;
    let usedBytes = 0;
    if (memCfg.enabled) {
      const split = memoryEngine.splitTurnsByRecentFloors(history, memCfg.recentFullFloors);
      const recentMsgPairs = [];
      let msgDepth = depthOffset;
      for (let i = split.fullEntries.length - 1; i >= 0; i--) {
        const { turn: t, includeUserFull } = split.fullEntries[i];
        const aiDepth = msgDepth;
        if (!t.userOnly) msgDepth++;
        const userDepth = t.userMessage && includeUserFull ? msgDepth++ : aiDepth + 1;
        const turnMsgs = [];
        if (t.userMessage && includeUserFull) {
          const userText = effectiveRegexScripts.length > 0
            ? regexEngine.applyRegexScripts(t.userMessage, effectiveRegexScripts, {
                placement: 1,
                target: 'prompt',
                depth: userDepth,
                macroCtx: turnMacroCtx(t),
              })
            : t.userMessage;
          if (userText.trim()) turnMsgs.push({ role: 'user', content: userText.trim() });
        }
        if (!t.userOnly) {
          const aiText = sanitizeAiHistoryForDirectPrompt(
            t.narrative,
            effectiveRegexScripts,
            aiDepth,
            turnMacroCtx(t),
            { memoryEngine, regexEngine }
          );
          if (aiText) turnMsgs.push({ role: 'assistant', content: aiText });
        }
        const combined = turnMsgs.map(m => m.content).join('\n');
        const tok = storyLogMod.estimateContextTokens(combined);
        const bytes = Buffer.byteLength(combined, 'utf8');
        if (recentMsgPairs.length > 0 && (usedTokens + tok > maxContextTokens || usedBytes + bytes > maxContextBytes)) {
          break;
        }
        recentMsgPairs.push(turnMsgs);
        usedTokens += tok;
        usedBytes += bytes;
      }
      recentMsgPairs.reverse();

      const summaryLines = [];
      const boundaryEntry = split.fullEntries[0];
      if (boundaryEntry && !boundaryEntry.includeUserFull && boundaryEntry.turn.userMessage?.trim()) {
        const line = `- [Turn #${boundaryEntry.turn.index} · ${boundaryEntry.turn.userName || userName}] ${boundaryEntry.turn.userMessage.trim()}`;
        const tok = storyLogMod.estimateContextTokens(line);
        const bytes = Buffer.byteLength(line, 'utf8');
        if (usedTokens + tok <= maxContextTokens && usedBytes + bytes <= maxContextBytes) {
          summaryLines.push(line);
          usedTokens += tok;
          usedBytes += bytes;
        }
      }
      for (let i = split.summarizedTurns.length - 1; i >= 0; i--) {
        const t = split.summarizedTurns[i];
        const summary = (t.memorySummary && t.memorySummary.trim())
          || memoryEngine.extractMemorySummary(t.narrative || '').summary
          || memoryEngine.buildFallbackSummary(t, Math.max(160, memCfg.summaryLengthHint));
        const line = `- [Turn #${t.index}${t.userOnly ? ` · ${t.userName || userName}` : ''}] ${summary}`;
        const tok = storyLogMod.estimateContextTokens(line);
        const bytes = Buffer.byteLength(line, 'utf8');
        if (usedTokens + tok > maxContextTokens || usedBytes + bytes > maxContextBytes) break;
        summaryLines.push(line);
        usedTokens += tok;
        usedBytes += bytes;
      }
      summaryLines.reverse();
      if (summaryLines.length > 0) {
        chatMessages.push({
          role: 'system',
          content: `[Earlier Story Summary]\n${summaryLines.join('\n')}`,
        });
      }
      for (const pair of recentMsgPairs) {
        chatMessages.push(...pair);
      }
    } else {
      const keptTurnMsgs = [];
      let msgDepth = depthOffset;
      for (let i = history.length - 1; i >= 0; i--) {
        const t = history[i];
        const aiDepth = msgDepth;
        if (!t.userOnly) msgDepth++;
        const userDepth = t.userMessage ? msgDepth++ : aiDepth + 1;
        const turnMsgs = [];
        if (t.userMessage) {
          const userText = effectiveRegexScripts.length > 0
            ? regexEngine.applyRegexScripts(t.userMessage, effectiveRegexScripts, {
                placement: 1,
                target: 'prompt',
                depth: userDepth,
                macroCtx: turnMacroCtx(t),
              })
            : t.userMessage;
          if (userText.trim()) turnMsgs.push({ role: 'user', content: userText.trim() });
        }
        if (!t.userOnly) {
          const aiText = sanitizeAiHistoryForDirectPrompt(
            t.narrative,
            effectiveRegexScripts,
            aiDepth,
            turnMacroCtx(t),
            { memoryEngine, regexEngine }
          );
          if (aiText) turnMsgs.push({ role: 'assistant', content: aiText });
        }
        const combined = turnMsgs.map(m => m.content).join('\n');
        const tok = storyLogMod.estimateContextTokens(combined);
        const bytes = Buffer.byteLength(combined, 'utf8');
        if (keptTurnMsgs.length > 0 && (usedTokens + tok > maxContextTokens || usedBytes + bytes > maxContextBytes)) {
          break;
        }
        keptTurnMsgs.push(turnMsgs);
        usedTokens += tok;
        usedBytes += bytes;
      }
      keptTurnMsgs.reverse();
      for (const pair of keptTurnMsgs) {
        chatMessages.push(...pair);
      }
    }
  }

  if (trimmedUserInput) {
    const renderedUserInput = effectiveRegexScripts.length > 0
      ? regexEngine.applyRegexScripts(trimmedUserInput, effectiveRegexScripts, {
          placement: 1,
          target: 'prompt',
          depth: 0,
          macroCtx,
        }).trim()
      : trimmedUserInput;
    if (renderedUserInput) {
      chatMessages.push({ role: 'user', content: renderedUserInput });
    }
  }

  // Insert @D depth blocks into chatMessages without index drift
  allDepthBlocks.sort(presetParser.compareInChatDepthBlocks);
  const slotMap = new Map();
  const baseChatLen = chatMessages.length;
  for (const blk of allDepthBlocks) {
    const d = Math.max(0, Math.floor(blk.depth ?? 0));
    const idx = Math.max(0, baseChatLen - d);
    if (!slotMap.has(idx)) slotMap.set(idx, []);
    slotMap.get(idx).push({ role: blk.role, content: blk.content });
  }
  const chatMessagesWithDepth = [];
  for (let i = 0; i <= baseChatLen; i++) {
    const injected = slotMap.get(i);
    if (injected) chatMessagesWithDepth.push(...injected);
    if (i < baseChatLen) chatMessagesWithDepth.push(chatMessages[i]);
  }

  // Split trailing assistant_prefill from afterHistory so layout guide / state / memoryContract sit BEFORE it
  let prefillStart = afterHistory.length;
  while (prefillStart > 0 && afterHistory[prefillStart - 1].role === 'assistant') {
    prefillStart -= 1;
  }
  const afterHistoryNonPrefill = afterHistory.slice(0, prefillStart);
  const trailingPrefills = afterHistory.slice(prefillStart);

  const tailSystemBlocks = [];
  const compactState = typeof promptAssembler.formatCompactState === 'function'
    ? promptAssembler.formatCompactState(session.state || ctx.types.createDefaultState(), card.name)
    : '';
  if (compactState) tailSystemBlocks.push({ role: 'system', content: compactState });
  if (cfg.authorsNoteEnabled && cfg.authorsNote?.trim()) {
    const note = renderText(cfg.authorsNote.trim()).trim();
    if (note) tailSystemBlocks.push({ role: 'system', content: `[Author's Note]\n${note}` });
  }
  const rawMemoryContract = memoryEngine.buildMemoryPromptInstruction(cfg.memoryPlugin);
  if (rawMemoryContract) {
    const directMemoryContract = rawMemoryContract.replace(/story_commit_turn\s*的\s*narrative\s*参数正文末尾/g, '回复正文末尾');
    tailSystemBlocks.push({ role: 'system', content: directMemoryContract });
  }
  const outputMode = cfg.imBridge?.outputFormat?.mode || 'clean';
  if (outputMode !== 'raw' && outputMode !== 'summary') {
    tailSystemBlocks.push({ role: 'system', content: WECHAT_RP_LAYOUT_GUIDE });
  }

  let messages = [
    ...beforeHistory,
    ...chatMessagesWithDepth,
    ...afterHistoryNonPrefill,
    ...tailSystemBlocks,
    ...trailingPrefills,
  ].filter(m => typeof m.content === 'string' && m.content.trim().length > 0);

  // Optional sensitive-word bopomofo filter
  if (cfg.sensitiveWordFilter?.enabled && typeof bopomofoMod.filterSensitiveWordsToBopomofo === 'function') {
    let totalHits = 0;
    messages = messages.map(m => {
      const res = bopomofoMod.filterSensitiveWordsToBopomofo(m.content, cfg.sensitiveWordFilter);
      totalHits += res.hitCount || 0;
      return { role: m.role, content: res.text };
    });
    if (totalHits > 0 && typeof bopomofoMod.buildBopomofoFilterHint === 'function') {
      const hint = bopomofoMod.buildBopomofoFilterHint(cfg.sensitiveWordFilter);
      if (hint && hint.trim()) {
        const insertAt = Math.max(0, messages.length - trailingPrefills.length);
        messages.splice(insertAt, 0, { role: 'system', content: hint.trim() });
      }
    }
  }

  const finalTrailingPrefills = [];
  for (let i = messages.length - 1; i >= 0 && messages[i].role === 'assistant' && finalTrailingPrefills.length < trailingPrefills.length; i--) {
    finalTrailingPrefills.unshift(messages[i].content);
  }
  let prefillText = finalTrailingPrefills.join('\n\n');
  const sampling = extractSamplingParams(preset);
  let requestPayload = null;

  if (spreset) {
    const vmOpts = {
      chatId: storyKey,
      chat: [],
      chatMetadata: {},
      substituteParams: s => macroEngine.evaluateMacros(String(s ?? ''), macroCtx),
    };
    const spresetTools = resolveSpresetTools(spreset, vmOpts);
    let workingMessages = messages.map(m => ({ role: m.role, content: m.content }));
    let squashStop;
    if (spreset.ChatSquash?.enabled === true) {
      const squashed = applySpresetChatSquash(workingMessages, spreset.ChatSquash);
      workingMessages = squashed.messages;
      squashStop = squashed.stop;
    }
    const modelName = typeof payload.model === 'string' && payload.model.trim()
      ? payload.model.trim()
      : '';
    const chatCompletionSource = typeof payload.chatCompletionSource === 'string' && payload.chatCompletionSource.trim()
      ? payload.chatCompletionSource.trim()
      : '';
    const baseRequest = {
      ...(modelName ? { model: modelName } : {}),
      ...(chatCompletionSource ? { chat_completion_source: chatCompletionSource } : {}),
      messages: workingMessages,
      ...(spresetTools.length > 0 ? { tools: spresetTools } : {}),
      ...samplingToOpenAiFields(sampling),
      ...(squashStop ? { stop: squashStop } : {}),
    };

    const frpCfg = spreset.FinalRequestProcessing;
    if (frpCfg?.enabled && typeof frpCfg.script === 'string' && frpCfg.script.trim()) {
      try {
        const frpRes = await invokeSpresetScript(
          frpCfg.script,
          { request: baseRequest },
          vmOpts,
          'spreset-frp.js'
        );
        const candidate = (frpRes.ok && frpRes.value && typeof frpRes.value === 'object' && !Array.isArray(frpRes.value))
          ? frpRes.value
          : null;
        if (frpRes.skipped && (spresetTools.length > 0 || spreset.ChatSquash?.enabled === true)) {
          delete baseRequest.chat_completion_source;
          requestPayload = baseRequest;
        } else if (candidate && Array.isArray(candidate.messages)) {
          delete candidate.chat_completion_source;
          requestPayload = candidate;
          prefillText = '';
        }
      } catch (err) {
        console.error('[tavern-bridge-cli] SPreset FinalRequestProcessing error:', err instanceof Error ? err.message : String(err));
      }
    } else if (spresetTools.length > 0 || spreset.ChatSquash?.enabled === true) {
      delete baseRequest.chat_completion_source;
      requestPayload = baseRequest;
    }
  }

  return {
    ok: true,
    storyKey,
    expectedCardId: card.id,
    expectedTurnCount: turns.length,
    cardName: card.name,
    slotId,
    resolvedUserInput,
    messages,
    prefillText,
    sampling,
    requestPayload,
    hasSpreset,
  };
}

async function commitDirectTurn(ctx, payload) {
  if (!payload || typeof payload !== 'object') return fail('INVALID_ARGUMENT');
  const cfg = ctx.storage.getConfig();
  const card = cfg.activeCardId ? ctx.storage.getCard(cfg.activeCardId) : null;
  const scoped = scope(cfg, ctx.resolveStoryKey);
  const requestedStoryKey = typeof payload.storyKey === 'string' ? payload.storyKey.trim() : '';
  const expectedCardId = typeof payload.expectedCardId === 'string' ? payload.expectedCardId.trim() : '';
  const hasExpectedTurnCount = payload.expectedTurnCount !== undefined && payload.expectedTurnCount !== null;
  const expectedTurnCountValid = !hasExpectedTurnCount || (
    Number.isInteger(payload.expectedTurnCount) &&
    payload.expectedTurnCount >= 0 &&
    ctx.log.readTurns(scoped.storyKey).length === payload.expectedTurnCount
  );
  if (
    cfg.enabled !== true ||
    !requestedStoryKey ||
    requestedStoryKey !== scoped.storyKey ||
    (expectedCardId && cfg.activeCardId !== expectedCardId) ||
    !expectedTurnCountValid
  ) {
    return {
      ok: false,
      code: 'STALE_TURN',
      message: '本轮生成期间角色卡、存档或 RP 状态已变更，已放弃写入。',
    };
  }
  const storyKey = scoped.storyKey;
  const rawReply = typeof payload.rawReply === 'string'
    ? payload.rawReply
    : (typeof payload.narrative === 'string' ? payload.narrative : '');
  const toolCalls = Array.isArray(payload.toolCalls) ? payload.toolCalls : [];
  const preset = cfg.activePresetId ? ctx.storage.getPreset(cfg.activePresetId) : null;
  const spreset = preset ? loadActiveSpreset(dataDir, preset.id) : null;

  let processedReply = rawReply;
  if (spreset) {
    const vmOpts = { chatId: storyKey, chat: [], chatMetadata: {} };
    const tcfCfg = spreset.OutputPreprocessing?.toolCallFormatter;
    if (toolCalls.length > 0 && tcfCfg?.enabled && typeof tcfCfg.script === 'string' && tcfCfg.script.trim()) {
      const normalizedCalls = toolCalls.map(c => {
        if (!c || typeof c !== 'object') return c;
        const fn = c.function && typeof c.function === 'object' ? c.function : null;
        const name = c.name ?? fn?.name ?? '';
        const args = c.arguments !== undefined ? c.arguments : (fn?.arguments ?? '');
        return {
          ...c,
          name,
          arguments: args,
          ...(fn ? { function: { ...fn, name: fn.name ?? name, arguments: fn.arguments ?? args } } : {}),
        };
      });
      try {
        const fmtRes = await invokeSpresetScript(
          tcfCfg.script,
          { calls: normalizedCalls, defaultText: processedReply },
          vmOpts,
          'spreset-tool-call-formatter.js'
        );
        if (fmtRes.ok && typeof fmtRes.value === 'string' && fmtRes.value.trim()) {
          processedReply = fmtRes.value;
        }
      } catch (err) {
        console.error('[tavern-bridge-cli] SPreset toolCallFormatter passthrough/error:', err instanceof Error ? err.message : String(err));
        processedReply = rawReply;
      }
    }
    const opCfg = spreset.OutputPreprocessing;
    if (opCfg?.enabled && typeof opCfg.script === 'string' && opCfg.script.trim() && processedReply) {
      try {
        const opRes = await invokeSpresetScript(
          opCfg.script,
          { buffer: processedReply, final: true, state: {} },
          vmOpts,
          'spreset-output-preprocessing.js'
        );
        if (opRes.ok) {
          if (typeof opRes.value === 'string') {
            processedReply = opRes.value;
          } else if (opRes.value && typeof opRes.value === 'object' && typeof opRes.value.output === 'string') {
            processedReply = opRes.value.output;
          }
        }
      } catch (err) {
        console.error('[tavern-bridge-cli] SPreset OutputPreprocessing error:', err instanceof Error ? err.message : String(err));
      }
    }
  }

  if (!processedReply.trim()) {
    return { ok: false, code: 'EMPTY_REPLY', message: '模型未返回有效回复正文。' };
  }

  const [mvu, regexEngine, storyLogMod, deps] = await Promise.all([
    load('core/mvu-engine'),
    load('core/regex-engine'),
    load('core/story-log'),
    loadTurnRenderDeps(ctx),
  ]);

  const userName = cfg.userName || 'User';
  const session = ctx.storage.getSession('default');
  if (card) {
    const allBooks = collectActiveLorebooks(ctx, cfg, card, storyKey);
    const selectedGreeting = resolveSelectedGreeting(card, cfg, storyKey);
    const { statData, initialized } = initMvuStatDataIfEmpty({
      session,
      allBooks,
      selectedGreeting,
      userName,
      charName: card.name,
      mvu,
    });
    if (initialized) session.statData = statData;
  }

  const prefillText = typeof payload.prefillText === 'string' ? payload.prefillText : '';
  let fullReply = processedReply;
  if (prefillText && !fullReply.startsWith(prefillText)) {
    const trimmedPrefill = prefillText.trim();
    if (trimmedPrefill && !fullReply.trimStart().startsWith(trimmedPrefill)) {
      fullReply = prefillText + fullReply;
    }
  }

  const healed = regexEngine.closeDanglingCotTags(fullReply);
  const spresetClean = spreset
    ? extractSpresetThinkingAndUnwrapGame(healed)
    : { thinking: [], cleaned: healed };
  if (spreset && !spresetClean.cleaned.trim()) {
    return { ok: false, code: 'EMPTY_REPLY', message: '模型未返回有效回复正文。' };
  }
  const cleanedReplyForCommit = spreset ? spresetClean.cleaned : healed;
  const externalThought = typeof payload.thought === 'string' ? payload.thought.trim() : '';
  const extractedThinking = typeof deps.formatter?.extractThinkingBlocks === 'function'
    ? deps.formatter.extractThinkingBlocks(cleanedReplyForCommit)
    : { thinking: [], stripped: cleanedReplyForCommit };
  const thoughtParts = [];
  const seenThoughts = new Set();
  for (const part of [externalThought, ...spresetClean.thinking, ...(extractedThinking.thinking || [])]) {
    const cleaned = String(part || '').trim();
    if (cleaned && !seenThoughts.has(cleaned)) {
      seenThoughts.add(cleaned);
      thoughtParts.push(cleaned);
    }
  }
  const mergedThought = thoughtParts.join('\n\n') || undefined;

  // Run MVU on cleanedReplyForCommit (matches upstream commit-turn.js; applyMvuUpdates ignores CoT spans natively)
  const mvuCommands = [];
  const mvuRes = mvu.applyMvuUpdates(session.statData ?? {}, cleanedReplyForCommit, {
    userName,
    charName: card?.name,
    onCommand: cmd => mvuCommands.push(cmd),
  });
  session.statData = mvuRes.statData;
  session.lastCommittedMvuSignature = `${card?.id ?? 'none'}#${scoped.slotId}|${mvu.computeMvuBlockSignature(cleanedReplyForCommit)}`;

  const splitRes = mvuRes.displayText !== undefined
    ? { cleanedText: mvuRes.cleanedText, displayText: mvuRes.displayText }
    : mvu.splitMvuNarrative(mvuRes.cleanedText);
  // Strip already-extracted thinking blocks from stored narrative so includeThinking never duplicates them
  const strippedAfterMvu = typeof deps.formatter?.extractThinkingBlocks === 'function'
    ? deps.formatter.extractThinkingBlocks(splitRes.cleanedText).stripped
    : splitRes.cleanedText;
  const narrativeCleaned = (strippedAfterMvu && strippedAfterMvu.trim())
    ? strippedAfterMvu
    : splitRes.cleanedText;
  const text = storyLogMod.storyTurnText(narrativeCleaned, splitRes.displayText);

  // Extract options before display regex mutates or folds custom tags
  const normalizedOptions = extractWeChatOptions(
    { narrative: text.narrative, displayNarrative: text.displayNarrative },
    deps.formatter
  );

  // Apply AI output regex scripts (placement: 2) for display layer
  const effectiveRegexScripts = regexEngine.resolveRegexScripts(
    ctx.storage.getGlobalRegexScripts(),
    preset,
    card
  );
  const displayRegexScripts = spreset
    ? effectiveRegexScripts.filter(r => !FRONTEND_HTML_WIDGET_REPLACE_RE.test(String(r?.replaceString ?? '')))
    : effectiveRegexScripts;
  let finalDisplayNarrative = text.displayNarrative;
  if (displayRegexScripts.length > 0) {
    const displaySource = text.displayNarrative ?? text.narrative;
    const regexApplied = regexEngine.applyRegexScripts(displaySource, displayRegexScripts, {
      placement: 2,
      target: 'display',
      depth: 0,
      macroCtx: {
        char: card?.name || 'Character',
        user: userName,
        persona: cfg.userPersona,
        scenario: card?.scenario,
        vars: { ...(session.variables || {}) },
        statData: session.statData,
      },
    });
    if (regexApplied !== text.narrative) {
      finalDisplayNarrative = regexApplied;
    }
  }

  const userInputRaw = typeof payload.userInput === 'string'
    ? payload.userInput
    : (typeof payload.userMessage === 'string' ? payload.userMessage : '');
  const resolvedUserMessage = userInputRaw.trim() || undefined;
  const stateSnap = { ...(session.state || ctx.types.createDefaultState()), updatedAt: new Date().toISOString() };

  const turn = ctx.log.appendTurn(storyKey, {
    userMessage: resolvedUserMessage,
    userName,
    narrative: text.narrative,
    ...(finalDisplayNarrative !== undefined ? { displayNarrative: finalDisplayNarrative } : {}),
    ...(mvuCommands.length ? { mvuCommands } : {}),
    thought: mergedThought,
    memorySummary: text.memorySummary || undefined,
    statsSnapshot: stateSnap,
    statData: session.statData,
    options: normalizedOptions.length > 0 ? normalizedOptions : undefined,
  });

  session.state = stateSnap;
  session.turnCount = ctx.log.readTurns(storyKey).length;
  session.latestOptions = normalizedOptions;
  session.directorTurnState = 'committed';
  session.directorCommittedAt = Date.now();
  ctx.storage.saveSession(session);

  const rendered = formatWeChatTurnMessages({
    turn,
    charName: card?.name,
    userName,
    format: cfg.imBridge?.outputFormat,
    ...deps,
  });

  return {
    ok: true,
    hasNewTurn: true,
    turnIndex: turn.index,
    formattedText: rendered.formattedText,
    formattedMessages: rendered.messages,
  };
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
    const outputMode = cfg.imBridge?.outputFormat?.mode || 'clean';
    const layoutGuide = (outputMode === 'raw' || outputMode === 'summary') ? '' : WECHAT_RP_LAYOUT_GUIDE;
    const latestOptions = extractSelectableOptionsForPreTurn(state.turns, state.card, cfg);
    return { ok: true, storyKey: state.storyKey, slotId: state.slotId, cardName: state.card.name,
      beforeCount: state.turns.length, beforeLastTurnId: state.turns.at(-1)?.turnId || '',
      layoutGuide, latestOptions };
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
    const deps = await loadTurnRenderDeps(ctx);
    const renderedTurns = added.map(turn => formatWeChatTurnMessages({
      turn,
      charName: card?.name,
      userName: cfg.userName,
      format: cfg.imBridge?.outputFormat,
      ...deps,
    }));
    const formattedText = renderedTurns.map(r => r.formattedText).filter(Boolean).join('\n\n---\n\n');
    const formattedMessages = renderedTurns.flatMap(r => r.messages).filter(Boolean);
    return { ok: true, hasNewTurn: added.length > 0, floorIndex: added.at(-1)?.index || 0, formattedText, formattedMessages };
  }
  if (
    command === 'assemble-direct-messages' ||
    command === 'commit-direct-turn' ||
    command === 'prepare-retry' ||
    command === 'restore-retry-turn'
  ) {
    let payload;
    try {
      payload = await readStdinJson();
    } catch (err) {
      if (err && err.code === 'PAYLOAD_TOO_LARGE') {
        return { ok: false, code: 'PAYLOAD_TOO_LARGE', message: '输入数据超过 16MB 上限，已拒绝处理。' };
      }
      throw err;
    }
    if (command === 'assemble-direct-messages') return assembleDirectMessages(ctx, payload);
    if (command === 'commit-direct-turn') return commitDirectTurn(ctx, payload);
    if (command === 'prepare-retry') return prepareRetry(ctx, payload);
    return restoreRetryTurn(ctx, payload);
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
