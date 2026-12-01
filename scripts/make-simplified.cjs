#!/usr/bin/env node
/*
 * Makes the table behind the Traditional/Simplified switch: src/_data/hans.json.
 *
 * Run again after changing any Chinese text:
 *   npm install --prefix .tts/opencc opencc-js@1
 *   NODE_PATH=.tts/opencc/node_modules node scripts/make-simplified.cjs
 *
 * The pages stay in Traditional Chinese. The switch replaces one character with
 * one character, so the highlighting stays in step with the audio. The script
 * stops if a character would need a different result in different places.
 */
const fs = require('fs');
const path = require('path');
const OpenCC = require('opencc-js');

const SRC = path.join(__dirname, '..', 'src');
// Kept as written: the Simplified form is missing from many fonts.
const KEEP = new Set(['鈇']);
// Forms chosen for this site, in place of the converter's.
const OVERRIDE = new Map([['燄', '焰'], ['噉', '啖'], ['鼈', '鳖'], ['毘', '毗'], ['啗', '啖'], ['瞋', '嗔'], ['旛', '幡'], ['勑', '敕'], ['吒', '吒']]);
const HAN = /[㐀-䶿一-鿿\u{20000}-\u{3ffff}]/u;

function files(folder) {
    return fs.readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
        const full = path.join(folder, entry.name);
        if (entry.isDirectory()) return entry.name === 'audio' ? [] : files(full);
        return /\.(md|njk|json)$/.test(entry.name) && !['hans.json', '_player.njk', '_script-switch.njk'].includes(entry.name)
            ? [full]
            : [];
    });
}

const convert = OpenCC.Converter({ from: 't', to: 'cn' });
const table = new Map();
for (const file of files(SRC)) {
    for (const line of fs.readFileSync(file, 'utf8').split('\n')) {
        if (!HAN.test(line)) continue;
        const before = [...line];
        const after = [...convert(line)];
        if (before.length !== after.length) throw new Error(`Length changes in ${file}: ${line}`);
        before.forEach((char, i) => {
            if (!HAN.test(char)) return;
            const result = KEEP.has(char) ? char : OVERRIDE.get(char) || after[i];
            if (table.has(char) && table.get(char) !== result) {
                throw new Error(`${char} becomes both ${table.get(char)} and ${result} (${file}: ${line})`);
            }
            table.set(char, result);
        });
    }
}

const changed = [...table].filter(([from, to]) => from !== to).sort();
// The page pairs the two strings position by position, in JavaScript's units.
for (const pair of changed.flat()) {
    if (pair.length !== 1) throw new Error(`${pair} is outside the basic range; add it to KEEP`);
}
fs.writeFileSync(
    path.join(SRC, '_data', 'hans.json'),
    JSON.stringify({ from: changed.map((p) => p[0]).join(''), to: changed.map((p) => p[1]).join('') }) + '\n'
);
console.log(`${changed.length} characters change, from ${table.size} in the site's text`);
