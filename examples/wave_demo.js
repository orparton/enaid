/**
 * enaid example: an animated ASCII wave, runnable with `v` in the sandbox.
 *
 * Plain Node.js, no dependencies, no network, no input: it paints a full
 * screen of sine-wave rows and exits well inside Piston's 3-second limit.
 * stdout keeps SGR colour, so the [ SANDBOX RUNNER ] modal shows the gradient.
 */

const WIDTH = 60;
const HEIGHT = 12;
const FRAMES = 3;
const SHADES = " .:-=+*#%@";

function wave(frame) {
  const rows = [];
  for (let y = 0; y < HEIGHT; y += 1) {
    let line = "";
    for (let x = 0; x < WIDTH; x += 1) {
      const phase = x / 6 + frame * (Math.PI / 4);
      const crest = (Math.sin(phase) + 1) / 2;
      const level = Math.round(crest * (HEIGHT - 1));
      const distance = Math.abs(level - y);
      // a bright crest with a two-row trail, blank elsewhere
      const shade =
        distance < 3 ? SHADES[SHADES.length - 1 - distance] : SHADES[0];
      line += shade;
    }
    rows.push(line);
  }
  return rows;
}

function colour(text, frame) {
  // 256-colour SGR: a slow drift through the terminal's cyan/green bands.
  const code = 51 + ((frame * 4) % 24);
  return `\x1b[38;5;${code}m${text}\x1b[0m`;
}

for (let frame = 0; frame < FRAMES; frame += 1) {
  const rows = wave(frame);
  for (const row of rows) {
    console.log(colour(row, frame));
  }
  if (frame < FRAMES - 1) {
    console.log();
  }
}

console.log("enaid~ wave demo: " + WIDTH + "x" + HEIGHT + ", " + FRAMES + " frames");
