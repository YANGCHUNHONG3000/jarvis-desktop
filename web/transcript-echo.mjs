// SPDX-License-Identifier: MIT

const digits = "零一二三四五六七八九";
const units = {十: 10, 百: 100, 千: 1000, 万: 10000};
// A single substitution is half a two-character reply. Only known homophones
// count at that length, and both syllables must match in order.
const sounds = new Map();
for (const group of ["蓝兰篮藍蘭籃", "晴情", "清青轻", "在再", "慢漫", "做作坐座",
  "账帐", "声生", "音因", "气汽", "元园圆", "带戴代", "路陆", "到道"]) {
  for (const char of group) sounds.set(char, group[0]);
}
const soundOf = char => sounds.get(char) || char;

function numberKey(word) {
  const value = word.replaceAll("〇", "零").replaceAll("两", "二");
  if (!/[十百千万]/u.test(value)) {
    return Array.from(value, char => digits.indexOf(char)).join("");
  }
  let total = 0, section = 0, digit = 0;
  for (const char of value) {
    if (char === "万") {
      total += (section + digit || 1) * units[char];
      section = digit = 0;
    } else if (units[char]) {
      section += (digit || 1) * units[char];
      digit = 0;
    } else digit = digits.indexOf(char);
  }
  return String(total + section + digit);
}

function normalize(text) {
  const chars = [], starts = [], ends = [];
  for (const part of text.matchAll(/[零〇一二两三四五六七八九十百千万]+|./gsu)) {
    const raw = part[0];
    const key = /^[零〇一二两三四五六七八九十百千万]/u.test(raw)
      ? numberKey(raw) : raw.normalize("NFKC").toLowerCase();
    for (const char of key) {
      if (!/[\p{L}\p{N}]/u.test(char)) continue;
      chars.push(char);
      starts.push(part.index);
      ends.push(part.index + raw.length);
    }
  }
  return {chars, key: chars.join(""), starts, ends};
}

function leadSounds(text) {
  const key = normalize(text).key.replace(/^(?:嗯|呃|额|啊|哦|唔|诶|哎|那个|这个|就是){1,3}(?=.{2})/u, "");
  return Array.from(key, soundOf).slice(0, 4);
}

function extraSyllable(shorter, longer) {
  return longer.length >= 3 && shorter[1] === longer[2] &&
    (shorter[0] === longer[0] || shorter[0] === longer[1]);
}

// ASR may revise the start of an interim. Require its sounds near the start
// of the final, so a matching word much later cannot hide a lost opening.
export function compatibleLead(initial, final) {
  const start = leadSounds(initial), end = leadSounds(final);
  const count = Math.min(start.length, end.length, 3);
  if (count < 2) return count === 1 && start.length === end.length && start[0] === end[0];
  if (start[0] === end[0] && start[1] === end[1]) return true;
  // An extra or missed syllable before or inside the first pair.
  if (extraSyllable(start, end) || extraSyllable(end, start)) return true;
  const matching = start.slice(0, count).filter((char, i) => char === end[i]).length;
  if (count === 3) return matching >= 2;
  // With only two syllables, a shared ending such as 色 or 的 is weak
  // evidence. A retained first sound allows a revision of the second.
  return start.length === 2 && start[0] === end[0];
}

// ASR sometimes skips a clause in the middle of two correctly heard fragments.
function skippedFragment(chars, reference) {
  for (let split = 2; split <= chars.length - 2; split++) {
    const prefix = chars.slice(0, split).join("");
    const start = reference.indexOf(prefix);
    if (start < 0) break;
    if (reference.includes(chars.slice(split).join(""), start + prefix.length)) return true;
  }
  return false;
}

function compare(raw, heard, source) {
  // Free starts along the reference let a recognizer open in the middle of a sentence.
  // Each row is the edit distance from an ASR prefix to substrings ending in that column.
  const ref = source.chars, chars = heard.chars;
  let last = new Uint32Array(ref.length + 1), next = last.slice();
  let fullCost = Infinity, cut = 0, cutCost = 0, bestScore = 0;
  const rows = Math.min(chars.length, Math.ceil(ref.length * 1.35) + 2);
  for (let i = 1; i <= rows; i++) {
    let cost = Infinity, anchored = Infinity;
    next[0] = i;
    for (let j = 1; j <= ref.length; j++) {
      const equal = chars[i - 1] === ref[j - 1];
      next[j] = Math.min(last[j - 1] + Number(!equal), last[j] + 1, next[j - 1] + 1);
      cost = Math.min(cost, next[j]);
      if (equal && i >= 2 && j >= 2 && chars[i - 2] === ref[j - 2]) {
        anchored = Math.min(anchored, next[j]);
      }
    }
    if (i === chars.length) fullCost = cost;
    else if (i >= 4 && anchored <= Math.floor(i / 5)) {
      const boundary = /\p{P}/u.test(raw.slice(heard.ends[i - 1], heard.starts[i]));
      const score = i - 3 * anchored + (boundary ? 2 : 0);
      if ((boundary || i >= 5) && score > bestScore) {
        bestScore = score;
        cut = i;
        cutCost = anchored;
      }
    }
    [last, next] = [next, last];
  }
  return {fullCost, cut, cutCost};
}

export function classify(rawTranscript, spokenText, {final = false, previous = ""} = {}) {
  const raw = rawTranscript.trim();
  const heard = normalize(raw);
  const size = heard.chars.length;
  const literal = raw.replace(/[\p{P}\s]/gu, "");
  const shortHan = /^\p{Script=Han}{1,3}$/u.test(literal) ? Array.from(literal).length : 0;
  const reference = normalize(Array.isArray(spokenText) ? spokenText.join("") : spokenText || "");
  if (!size) return {kind: "ambiguous", text: ""};
  if (reference.key.includes(heard.key)) return {kind: "echo", text: ""};
  if (size === 1 || shortHan === 1) {
    if (final && heard.key === "停") return {kind: "speech", text: raw};
    return {kind: "ambiguous", text: ""};
  }
  if (size === 2) {
    const [first, second] = heard.chars.map(soundOf);
    if (reference.chars.some((char, i) => soundOf(char) === first && soundOf(reference.chars[i + 1]) === second)) {
      return {kind: "echo", text: ""};
    }
  }
  if (size <= reference.chars.length && skippedFragment(heard.chars, reference.key)) {
    return {kind: "echo", text: ""};
  }

  const {fullCost, cut, cutCost} = compare(raw, heard, reference);
  const rest = size - cut;
  // Two wholly novel trailing characters can already be a complete Mandarin reply.
  const addedSpeech = cut > 0 && rest >= 2 && fullCost - cutCost >= rest;
  if (size >= 3 && fullCost <= Math.max(1, Math.floor((size + 1) / 4)) && !addedSpeech) {
    return {kind: size === 3 ? "ambiguous" : "echo", text: ""};
  }
  if (rest < 2) return {kind: "ambiguous", text: ""};
  const prefix = heard.chars.slice(0, cut).join("");
  const suffix = heard.chars.slice(cut).join("");
  const before = normalize(previous).key;
  const priorSuffix = before.startsWith(prefix) ? before.slice(prefix.length) : "";
  const priorSounds = Array.from(priorSuffix, soundOf).join("");
  const stable = Array.from(priorSuffix).length >= 2 && Array.from(suffix, soundOf).join("").startsWith(priorSounds);
  if (!final && (rest < 4 || shortHan) && !stable) {
    if (!cut && reference.key && shortHan >= 2) {
      const referenceSounds = new Set(reference.chars.map(soundOf));
      if (heard.chars.every(char => !referenceSounds.has(soundOf(char)))) {
        return {kind: "candidate", text: raw};
      }
    }
    return {kind: "ambiguous", text: ""};
  }
  return {kind: "speech", text: cut ? raw.slice(heard.starts[cut]) : raw};
}
