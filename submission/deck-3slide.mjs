// Aegis: 3-slide deck generator.
//
//   cd submission && npm install && node deck-3slide.mjs
//
// Everything is a native PowerPoint text box or shape, so the output stays
// hand-editable. Design follows DESIGN.md (light theme) with Segoe UI + Consolas
// standing in for Instrument Sans + IBM Plex Mono, which are not installed on
// Windows by default and would silently fall back on a judge's machine.

import PptxGenJS from "pptxgenjs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ASSETS = path.join(HERE, "deck-assets");
const OUT = path.join(HERE, "Aegis-3-Slide-Deck.pptx");

/* ---------------------------------------------------------------- palette */
const BG = "F5F6F8";
const CARD = "FFFFFF";
const CARD2 = "EEF0F3";
const LINE = "E1E4EA";
const INK = "14171D";
const INK2 = "4B5563";
const INK3 = "6B7280";
const ACC = "E8590C";
const ACC_SOFT = "FDEBDD";
const ACC_LIGHT = "F5B183";
const OK = "16A34A";
const OK_BG = "DCFCE7";
const OK_LINE = "A7F3C0";
const DENY = "DC2626";
const DENY_BG = "FEE2E2";
const DENY_SOFT = "FEF2F2";
const DENY_LINE = "FCA5A5";
const HOLD = "B45309";
const HOLD_BG = "FEF3C7";
const HOLD_LINE = "FCD34D";

const SANS = "Segoe UI";
const MONO = "Consolas";

const W = 13.333;
const H = 7.5;
const M = 0.5;
const CW = W - M * 2;

const pptx = new PptxGenJS();
pptx.defineLayout({ name: "AEGIS16x9", width: W, height: H });
pptx.layout = "AEGIS16x9";
pptx.author = "Aarin";
pptx.company = "Aegis";
pptx.title = "Aegis: Governance Control Plane for Financial Agent Fleets";

/* ---------------------------------------------------------------- helpers */
const card = (s, x, y, w, h, o = {}) =>
  s.addShape(pptx.ShapeType.roundRect, {
    x, y, w, h, rectRadius: o.r ?? 0.09,
    fill: { color: o.fill ?? CARD },
    line: { color: o.line ?? LINE, width: o.lw ?? 0.75 },
    ...(o.shadow ? { shadow: o.shadow } : {}),
  });

const txt = (s, t, o) =>
  s.addText(t, { fontFace: SANS, color: INK, margin: 0, wrap: true, ...o });

const eyebrow = (s, t, x, y, w, color = INK2, fs = 8.5) =>
  txt(s, t, { x, y, w, h: 0.2, fontSize: fs, bold: true, color, charSpacing: 1.4, valign: "middle" });

const dotLabel = (s, t, x, y, w, color) => {
  s.addShape(pptx.ShapeType.ellipse, { x, y: y + 0.055, w: 0.09, h: 0.09, fill: { color } });
  eyebrow(s, t, x + 0.17, y, w, color);
};

const chip = (s, t, x, y, w, h, o = {}) => {
  s.addShape(pptx.ShapeType.roundRect, {
    x, y, w, h, rectRadius: o.r ?? 0.05,
    fill: { color: o.fill ?? CARD2 },
    line: { color: o.line ?? (o.fill ? o.fill : LINE), width: 0.6 },
  });
  txt(s, t, {
    x, y, w, h, fontSize: o.fs ?? 8.5, color: o.color ?? INK2,
    bold: o.bold ?? false, align: o.align ?? "center", valign: "middle",
    fontFace: o.mono ? MONO : SANS,
  });
};

const arrow = (s, x, y, w, o = {}) =>
  s.addShape(pptx.ShapeType.line, {
    x, y, w, h: 0,
    line: {
      color: o.color ?? INK3, width: o.width ?? 1,
      beginArrowType: o.back ? "triangle" : "none",
      endArrowType: o.back ? "none" : "triangle",
      dashType: o.dash ?? "solid",
    },
  });

const rule = (s, x, y, w, color = LINE, width = 0.75) =>
  s.addShape(pptx.ShapeType.line, { x, y, w, h: 0, line: { color, width } });

// text rotated 270deg, centred inside a vertical bar at (bx,by,bw,bh)
const vlabel = (s, t, bx, by, bw, bh, o = {}) =>
  txt(s, t, {
    x: bx + bw / 2 - bh / 2, y: by + bh / 2 - bw / 2, w: bh, h: bw, rotate: 270,
    fontSize: o.fs ?? 8, bold: true, color: o.color ?? INK3,
    align: "center", valign: "middle", charSpacing: o.cs ?? 0.6,
  });

/* ------------------------------------------------------------- page chrome */
function header(s, right) {
  s.background = { color: BG };
  s.addShape(pptx.ShapeType.roundRect, { x: M, y: 0.30, w: 0.30, h: 0.30, rectRadius: 0.07, fill: { color: ACC } });
  txt(s, "✓", { x: M, y: 0.30, w: 0.30, h: 0.30, fontSize: 13, bold: true, color: "FFFFFF", align: "center", valign: "middle" });
  txt(s, "Aegis", { x: M + 0.40, y: 0.28, w: 1.0, h: 0.34, fontSize: 16, bold: true, valign: "middle", charSpacing: -0.2 });
  s.addShape(pptx.ShapeType.line, { x: M + 1.28, y: 0.32, w: 0, h: 0.26, line: { color: LINE, width: 1 } });
  txt(s, "Governance control plane for financial agent fleets",
      { x: M + 1.42, y: 0.28, w: 5.2, h: 0.34, fontSize: 10, color: INK3, valign: "middle" });
  txt(s, right, { x: W - M - 5.8, y: 0.28, w: 5.8, h: 0.34, fontSize: 8.5, color: INK3, align: "right", valign: "middle", charSpacing: 0.4 });
  rule(s, M, 0.76, CW);
}

function title(s, big, sub) {
  txt(s, big, { x: M, y: 0.94, w: CW - 0.4, h: 0.42, fontSize: 23, bold: true, charSpacing: -0.4, valign: "middle" });
  txt(s, sub, { x: M, y: 1.40, w: CW - 1.2, h: 0.32, fontSize: 11, color: INK2, valign: "top", lineSpacing: 15 });
}

/* ============================================================== SLIDE 0 === */
{
  const s = pptx.addSlide();
  header(s, "CODESTREET 2026  ·  AN AMERICAN EXPRESS HACKATHON");

  const badgeW = 0.9;
  s.addShape(pptx.ShapeType.roundRect, {
    x: (W - badgeW) / 2, y: 1.15, w: badgeW, h: badgeW, rectRadius: 0.18,
    fill: { color: ACC },
  });
  txt(s, "✓", { x: (W - badgeW) / 2, y: 1.15, w: badgeW, h: badgeW, fontSize: 34, bold: true, color: "FFFFFF", align: "center", valign: "middle" });

  txt(s, "Aegis", { x: M, y: 2.15, w: CW, h: 1.0, fontSize: 64, bold: true, charSpacing: -1, align: "center", valign: "middle" });
  txt(s, "Governance control plane for financial agent fleets",
      { x: M, y: 3.25, w: CW, h: 0.34, fontSize: 15, color: INK2, align: "center", valign: "middle" });
  txt(s, "Every agent action is allowed, held or denied before it executes.",
      { x: M, y: 3.64, w: CW, h: 0.30, fontSize: 11, color: INK3, align: "center", valign: "middle" });

  rule(s, M, 4.10, CW);

  eyebrow(s, "BUILT BY", M, 4.32, CW, INK2, 9);
  const teamCardW = 3.0, teamGap = 0.4, teamY = 4.62, teamH = 1.55;
  const teamStartX = M + (CW - (teamCardW * 3 + teamGap * 2)) / 2;
  [
    ["Aryn", "A"],
    ["Tanvi", "T"],
    ["Aryavart", "A"],
  ].forEach(([name, initial], i) => {
    const x = teamStartX + i * (teamCardW + teamGap);
    card(s, x, teamY, teamCardW, teamH, { shadow: { type: "outer", color: "9AA1AD", opacity: 0.14, blur: 10, offset: 2, angle: 90 } });
    const avatarD = 0.68;
    const ax = x + teamCardW / 2 - avatarD / 2, ay = teamY + 0.24;
    s.addShape(pptx.ShapeType.ellipse, { x: ax, y: ay, w: avatarD, h: avatarD, fill: { color: ACC_SOFT }, line: { color: ACC, width: 1 } });
    txt(s, initial, { x: ax, y: ay, w: avatarD, h: avatarD, fontSize: 22, bold: true, color: ACC, fontFace: MONO, align: "center", valign: "middle" });
    txt(s, name, { x, y: ay + avatarD + 0.14, w: teamCardW, h: 0.30, fontSize: 16, bold: true, color: INK, align: "center", valign: "middle" });
  });
}

/* ============================================================== SLIDE 1 === */
{
  const s = pptx.addSlide();
  header(s, "AMEX HACKATHON 2026  ·  GOVERNANCE LAYER FOR FINANCIAL AGENTS");
  title(
    s,
    "Autonomous agents already move money. Nothing checks them first.",
    "Aegis is a policy enforcement point for money: every agent action is allowed, held or denied before it executes, in under a millisecond, on a record that cannot be quietly edited."
  );

  const PY = 1.90, PH = 4.52;
  const LX = M, LW = 5.55;
  const RX = 6.38, RW = 6.45;
  const AY = PY + 1.06, AH = 0.30, AGAP = 0.38;
  const BARY = AY - 0.08, BARH = 4 * AGAP + AH + 0.16;   // 1.98
  const agents = ["Bill pay", "Treasury", "Payroll", "FX desk", "Procurement"];

  /* ---------------- left: the problem ---------------- */
  card(s, LX, PY, LW, PH);
  dotLabel(s, "THE PROBLEM", LX + 0.34, PY + 0.22, 3.0, DENY);
  txt(s, "A fleet on shared rails turns one bad instruction into a systemic loss.",
      { x: LX + 0.34, y: PY + 0.48, w: LW - 0.68, h: 0.50, fontSize: 12.5, bold: true, lineSpacing: 16 });

  agents.forEach((a, i) => {
    chip(s, a, LX + 0.34, AY + i * AGAP, 1.30, AH, { fs: 8.5 });
    arrow(s, LX + 1.70, AY + i * AGAP + AH / 2, 1.08, { color: DENY_LINE, width: 1.25 });
  });
  txt(s, "no gate here", { x: LX + 1.70, y: AY + 0.64, w: 1.08, h: 0.16, fontSize: 7.5, color: DENY, align: "center", valign: "middle" });

  s.addShape(pptx.ShapeType.roundRect, {
    x: LX + 2.80, y: BARY, w: 0.40, h: BARH, rectRadius: 0.05,
    fill: { color: CARD2 }, line: { color: LINE, width: 0.75 },
  });
  vlabel(s, "SHARED PAYMENT RAIL", LX + 2.80, BARY, 0.40, BARH);

  arrow(s, LX + 3.24, BARY + BARH / 2, 0.36, { color: DENY, width: 1.5 });
  s.addShape(pptx.ShapeType.roundRect, {
    x: LX + 3.64, y: BARY + BARH / 2 - 0.38, w: 1.55, h: 0.76, rectRadius: 0.07,
    fill: { color: DENY_SOFT }, line: { color: DENY_LINE, width: 0.9 },
  });
  txt(s, [
    { text: "money leaves\n", options: { fontSize: 11, bold: true, color: DENY } },
    { text: "at machine speed", options: { fontSize: 8.5, color: DENY } },
  ], { x: LX + 3.64, y: BARY + BARH / 2 - 0.38, w: 1.55, h: 0.76, align: "center", valign: "middle", lineSpacing: 14 });

  txt(s, "any one of these is enough", { x: LX + 0.34, y: PY + 3.02, w: 3.0, h: 0.18, fontSize: 8, color: INK3, valign: "middle" });
  ["prompt injection", "compromised agent", "bad model update"].forEach((t, i) => {
    chip(s, t, LX + 0.34 + i * 1.63, PY + 3.24, 1.52, 0.50,
      { fill: DENY_SOFT, line: DENY_LINE, color: DENY, fs: 8.5, bold: true });
  });

  s.addShape(pptx.ShapeType.roundRect, {
    x: LX + 0.34, y: PY + 3.86, w: LW - 0.68, h: 0.44, rectRadius: 0.06,
    fill: { color: CARD2 }, line: { color: LINE, width: 0.75 },
  });
  txt(s, [
    { text: "Today's tooling logs and alerts after the money moved. ", options: { color: INK2 } },
    { text: "That is forensics, not prevention.", options: { color: INK, bold: true } },
  ], { x: LX + 0.48, y: PY + 3.86, w: LW - 0.96, h: 0.44, fontSize: 9.5, valign: "middle", lineSpacing: 12 });

  /* ---------------- right: the solution ---------------- */
  card(s, RX, PY, RW, PH);
  dotLabel(s, "THE SOLUTION", RX + 0.34, PY + 0.22, 3.0, ACC);
  txt(s, "Aegis sits on the rail and decides before the money moves.",
      { x: RX + 0.34, y: PY + 0.48, w: RW - 0.68, h: 0.50, fontSize: 12.5, bold: true, lineSpacing: 16 });

  agents.forEach((a, i) => {
    chip(s, a, RX + 0.34, AY + i * AGAP, 1.30, AH, { fs: 8.5 });
    arrow(s, RX + 1.70, AY + i * AGAP + AH / 2, 0.66, { color: INK3, width: 1.25 });
  });

  s.addShape(pptx.ShapeType.roundRect, {
    x: RX + 2.40, y: BARY, w: 0.46, h: BARH, rectRadius: 0.06,
    fill: { color: ACC }, line: { color: ACC, width: 1 },
  });
  vlabel(s, "POLICY ENFORCEMENT POINT", RX + 2.40, BARY, 0.46, BARH, { color: "FFFFFF" });

  [
    ["ALLOW", "executes, reserves the cap, posts to the ledger", OK, OK_BG, OK_LINE],
    ["HOLD", "waits for a named human approver, with a timeout", HOLD, HOLD_BG, HOLD_LINE],
    ["DENY", "never reaches the rail, and is still recorded", DENY, DENY_BG, DENY_LINE],
  ].forEach(([label, body, fg, bg, ln], i) => {
    const y = BARY + 0.03 + i * 0.66;
    arrow(s, RX + 2.90, y + 0.30, 0.30, { color: fg, width: 1.4 });
    s.addShape(pptx.ShapeType.roundRect, {
      x: RX + 3.24, y, w: 2.86, h: 0.60, rectRadius: 0.06,
      fill: { color: bg }, line: { color: ln, width: 0.8 },
    });
    txt(s, label, { x: RX + 3.38, y: y + 0.05, w: 1.2, h: 0.22, fontSize: 10, bold: true, color: fg, charSpacing: 0.8 });
    txt(s, body, { x: RX + 3.38, y: y + 0.28, w: 2.58, h: 0.28, fontSize: 8, color: INK2, lineSpacing: 10 });
  });

  txt(s, "measured on this build", { x: RX + 0.34, y: PY + 3.02, w: 3.0, h: 0.18, fontSize: 8, color: INK3, valign: "middle" });
  [
    ["0.74 ms", "median decision"],
    ["0.01 ms", "to halt the whole fleet"],
    ["hash chain", "tampering localized"],
  ].forEach(([n, l], i) => {
    const x = RX + 0.34 + i * 1.95;
    s.addShape(pptx.ShapeType.roundRect, { x, y: PY + 3.24, w: 1.87, h: 0.50, rectRadius: 0.06, fill: { color: ACC_SOFT }, line: { color: ACC_SOFT } });
    txt(s, n, { x: x + 0.12, y: PY + 3.29, w: 1.63, h: 0.22, fontSize: 11.5, bold: true, color: ACC, fontFace: MONO, valign: "middle" });
    txt(s, l, { x: x + 0.12, y: PY + 3.52, w: 1.63, h: 0.18, fontSize: 7, color: INK2, valign: "middle" });
  });

  s.addShape(pptx.ShapeType.roundRect, {
    x: RX + 0.34, y: PY + 3.86, w: RW - 0.68, h: 0.44, rectRadius: 0.06,
    fill: { color: CARD2 }, line: { color: LINE, width: 0.75 },
  });
  txt(s, [
    { text: "Enforced before execution, not explained afterwards. ", options: { color: INK, bold: true } },
    { text: "The bad action never happens.", options: { color: INK2 } },
  ], { x: RX + 0.48, y: PY + 3.86, w: RW - 0.96, h: 0.44, fontSize: 9.5, valign: "middle", lineSpacing: 12 });

  s.addNotes(
    "Open on the risk, not the product. One agent with a payment tool is a contained risk. " +
    "A fleet sharing rails, running unattended, is a systemic one.\n\n" +
    "The gap: everything on the market logs and alerts after the money moved. That is forensics. " +
    "Aegis enforces, so the bad action never happens.\n\n" +
    "Land three numbers before moving on: 0.74 ms to decide, 0.01 ms to halt the whole fleet, " +
    "and an audit chain that localizes tampering to the exact record."
  );

  /* ---------------- proof strip ---------------- */
  rule(s, M, 6.62, CW);
  txt(s, [
    { text: "Built and measured, not proposed:  ", options: { bold: true, color: INK } },
    { text: "89 automated tests  ·  an adversarial suite replays 12 enforcement bypasses we found in our own build  ·  one command, no external services, runs offline", options: { color: INK2 } },
  ], { x: M, y: 6.76, w: CW, h: 0.30, fontSize: 9, valign: "middle" });
}

/* ============================================================== SLIDE 2 === */
{
  const s = pptx.addSlide();
  header(s, "ARCHITECTURE  ·  ONE GATE SEQUENCE, TWO ENTRY POINTS");
  title(
    s,
    "One ordered gate sequence. Every action. Fail-closed.",
    "The action path and the approval path call the same sequence, so releasing a held payment cannot outrun the kill switch, a revocation, or a cap that is already spent."
  );

  const BY = 1.86, BH = 2.72;

  /* ---- agent fleet ---- */
  card(s, M, BY, 1.72, BH, { fill: CARD2 });
  eyebrow(s, "AGENT FLEET", M + 0.16, BY + 0.16, 1.5);
  ["Bill pay", "Treasury", "Payroll", "FX desk", "Procurement"].forEach((a, i) => {
    chip(s, a, M + 0.16, BY + 0.46 + i * 0.34, 1.40, 0.28, { fill: CARD, fs: 8 });
  });
  txt(s, "identity is the bearer token.\nthe body's agent_id is discarded.",
      { x: M + 0.16, y: BY + 2.18, w: 1.44, h: 0.40, fontSize: 6.5, color: INK3, fontFace: MONO, lineSpacing: 8 });

  arrow(s, M + 1.78, BY + 1.30, 0.30, { color: INK3, width: 1.25 });

  /* ---- gateway ---- */
  const GX = 2.58, GW = 5.10;
  card(s, GX, BY, GW, BH, { shadow: { type: "outer", color: "9AA1AD", opacity: 0.14, blur: 10, offset: 2, angle: 90 } });
  eyebrow(s, "AEGIS GATEWAY", GX + 0.18, BY + 0.16, 2.2, ACC);
  txt(s, "FastAPI · one process · one lock", { x: GX + GW - 2.4, y: BY + 0.16, w: 2.22, h: 0.2, fontSize: 7, color: INK3, align: "right", valign: "middle", fontFace: MONO });

  const gates = [
    ["1", "kill switch engaged?", "DENY  halted", DENY],
    ["2", "agent revoked?", "DENY  revoked", DENY],
    ["3", "known agent?", "DENY  default-deny", DENY],
    ["4", "normalize FX to USD", "DENY  no rate", DENY],
    ["5", "policy permits it?", "DENY  policy", DENY],
    ["6", "caps and velocity?", "DENY  cap", DENY],
    ["7", "risk above threshold?", "HOLD  for a human", HOLD],
    ["8", "reserve cap, post ledger", "ALLOW  executed", OK],
  ];
  const RY = BY + 0.46, RH = 0.225, RG = 0.018;
  gates.forEach(([n, name, out, color], i) => {
    const y = RY + i * (RH + RG);
    const last = i === gates.length - 1;
    s.addShape(pptx.ShapeType.roundRect, {
      x: GX + 0.18, y, w: GW - 0.36, h: RH, rectRadius: 0.04,
      fill: { color: last ? OK_BG : CARD2 }, line: { color: last ? OK_LINE : LINE, width: 0.6 },
    });
    s.addShape(pptx.ShapeType.roundRect, { x: GX + 0.25, y: y + 0.037, w: 0.165, h: 0.15, rectRadius: 0.03, fill: { color: last ? OK : INK } });
    txt(s, n, { x: GX + 0.25, y: y + 0.037, w: 0.165, h: 0.15, fontSize: 6.5, bold: true, color: "FFFFFF", align: "center", valign: "middle" });
    txt(s, name, { x: GX + 0.49, y, w: 2.10, h: RH, fontSize: 8.5, color: INK, valign: "middle" });
    txt(s, out, { x: GX + GW - 1.95, y, w: 1.70, h: RH, fontSize: 7.5, bold: true, color, align: "right", valign: "middle", fontFace: MONO });
  });

  txt(s, "every outcome, allowed or not, is written to the chain before the caller hears back",
      { x: GX + 0.18, y: BY + 2.44, w: GW - 0.36, h: 0.18, fontSize: 7.5, color: INK3, align: "center", valign: "middle" });

  /* ---- operator console ---- */
  const CX = 8.30, CCW = W - M - CX;
  card(s, CX, BY, CCW, BH);
  eyebrow(s, "OPERATOR CONSOLE", CX + 0.18, BY + 0.16, 2.4);
  txt(s, "six role-gated personas", { x: CX + CCW - 2.2, y: BY + 0.16, w: 2.02, h: 0.2, fontSize: 7, color: INK3, align: "right", valign: "middle", fontFace: MONO });
  const IW = CCW - 0.36;
  s.addImage({ path: path.join(ASSETS, "console-band.png"), x: CX + 0.18, y: BY + 0.46, w: IW, h: IW / 2.379 });
  ["live feed", "policy + caps", "HOLD queue", "audit + verify"].forEach((t, i) => {
    chip(s, t, CX + 0.18 + i * (IW / 4), BY + 2.36, IW / 4 - 0.06, 0.24, { fs: 7, fill: CARD2 });
  });

  /* ---- the two links ---- */
  arrow(s, GX + GW + 0.06, BY + 1.02, 0.50, { color: INK3, width: 1.1 });
  txt(s, "live over\nWebSocket", { x: GX + GW, y: BY + 0.62, w: 0.62, h: 0.34, fontSize: 6.5, color: INK3, align: "center", lineSpacing: 8 });
  arrow(s, GX + GW + 0.06, BY + 1.72, 0.50, { color: INK3, width: 1.1, back: true, dash: "dash" });
  txt(s, "policy, caps,\nSTOP", { x: GX + GW, y: BY + 1.80, w: 0.62, h: 0.34, fontSize: 6.5, color: INK3, align: "center", lineSpacing: 8 });

  /* ---- audit chain band ---- */
  const ABY = 4.70;
  card(s, M, ABY, CW, 0.92);
  dotLabel(s, "TAMPER-EVIDENT AUDIT LOG", M + 0.20, ABY + 0.15, 3.4, ACC);
  txt(s, "agent actions and operator actions alike: who stopped the fleet, who raised a cap, who released a payment",
      { x: M + 3.70, y: ABY + 0.13, w: 5.2, h: 0.22, fontSize: 7.5, color: INK3, valign: "middle" });
  txt(s, "alter one record and the chain breaks.\nVerification names the exact sequence number.",
      { x: W - M - 4.3, y: ABY + 0.42, w: 4.1, h: 0.38, fontSize: 8.5, color: INK, bold: true, align: "right", valign: "middle", lineSpacing: 11 });

  ["a1f4…", "9c02…", "77be…", "e5d1…", "0b8a…", "4f36…", "c19d…", "6e70…"].forEach((h, i, arr) => {
    const x = M + 0.20 + i * 0.92;
    const bad = i === 5;
    s.addShape(pptx.ShapeType.roundRect, {
      x, y: ABY + 0.44, w: 0.78, h: 0.28, rectRadius: 0.04,
      fill: { color: bad ? DENY_BG : CARD2 }, line: { color: bad ? DENY : LINE, width: bad ? 1 : 0.6 },
    });
    txt(s, h, { x, y: ABY + 0.44, w: 0.78, h: 0.28, fontSize: 7.5, fontFace: MONO, color: bad ? DENY : INK2, align: "center", valign: "middle" });
    if (i < arr.length - 1) rule(s, x + 0.78, ABY + 0.58, 0.14, INK3, 1);
  });
  txt(s, "tampered", { x: M + 0.20 + 5 * 0.92, y: ABY + 0.73, w: 0.78, h: 0.14, fontSize: 6.5, color: DENY, align: "center", valign: "middle" });

  /* ---- durable store band ---- */
  const SBY = 5.72;
  card(s, M, SBY, CW, 0.70, { fill: CARD2 });
  eyebrow(s, "DURABLE STORE  ·  SQLITE WAL", M + 0.20, SBY + 0.13, 3.0);
  txt(s, "a restart does not clear a halt, a revocation, or a spent cap",
      { x: W - M - 4.2, y: SBY + 0.12, w: 4.0, h: 0.22, fontSize: 8, color: INK, bold: true, align: "right", valign: "middle" });
  ["policy versions", "spend counters", "hold queue", "control state", "counterparties", "ledger", "FX rates", "checkpoints", "audit chain"]
    .forEach((t, i) => {
      chip(s, t, M + 0.20 + i * 1.325, SBY + 0.38, 1.21, 0.22, { fs: 7, fill: CARD });
    });

  s.addNotes(
    "Read the eight gates out loud, in order. Nothing after the first failure runs.\n\n" +
    "The line that wins this slide: the approval path calls the same sequence. Releasing a held " +
    "payment re-runs every gate, so an operator approval cannot outrun the kill switch, a " +
    "revocation, or a cap that is already spent. Operator approval is a vote on risk, not an " +
    "override of enforcement.\n\n" +
    "The console on the right is a screenshot of the running build, not a mockup: 28 allowed, " +
    "28 denied, one held, and an incident that quarantined the rogue agent by itself."
  );

  /* ---- footnotes ---- */
  [
    "Check and reserve is atomic. One lock, single-threaded by design, so the measured number is the honest one.",
    "Policy-clean but high-risk actions are held for a human. They are never executed on a hunch.",
    "p50 0.74 ms end to end, including the durable audit write and the ledger posting.",
  ].forEach((t, i) => {
    const x = M + i * 4.15;
    s.addShape(pptx.ShapeType.rect, { x, y: 6.66, w: 0.035, h: 0.34, fill: { color: ACC } });
    txt(s, t, { x: x + 0.14, y: 6.64, w: 3.82, h: 0.38, fontSize: 8, color: INK2, valign: "middle", lineSpacing: 10 });
  });
}

/* ============================================================== SLIDE 3 === */
{
  const s = pptx.addSlide();
  header(s, "BUSINESS IMPACT  ·  UNIT ECONOMICS  ·  SCALE");
  title(
    s,
    "Three places it pays, priced on what it governs, scaled by adding workers.",
    "Aegis is infrastructure, not a feature. It earns on the surface American Express already owns: control over how money is allowed to move."
  );

  const CY = 1.86, CH = 4.62;
  const cols = [M, 4.66, 8.82];
  const CD = 3.96;

  /* ---------------- column 1: value ---------------- */
  card(s, cols[0], CY, CD, CH);
  dotLabel(s, "WHERE THE VALUE LANDS", cols[0] + 0.24, CY + 0.20, 3.4, ACC);

  [
    ["01", "Govern the agents Amex runs",
      "Automation savings without the tail risk. A rogue agent incident is a headline, not a line item.",
      "cost avoidance"],
    ["02", "Extend spend controls to clients' agents",
      "Amex already sells control over corporate spend. Aegis is that product for the agents doing the spending.",
      "new revenue, rails already owned"],
    ["03", "Own the agent-ready network",
      "As agentic commerce standardizes, the network that can prove agent authority is the one agents are allowed to use.",
      "franchise defense"],
  ].forEach(([n, h, b, tag], i) => {
    const y = CY + 0.54 + i * 1.34;
    s.addShape(pptx.ShapeType.roundRect, { x: cols[0] + 0.24, y, w: CD - 0.48, h: 1.22, rectRadius: 0.06, fill: { color: CARD2 }, line: { color: LINE, width: 0.6 } });
    txt(s, n, { x: cols[0] + 0.36, y: y + 0.09, w: 0.34, h: 0.22, fontSize: 9, bold: true, color: ACC, fontFace: MONO, valign: "middle" });
    txt(s, h, { x: cols[0] + 0.72, y: y + 0.08, w: CD - 1.02, h: 0.24, fontSize: 10.5, bold: true, valign: "middle" });
    txt(s, b, { x: cols[0] + 0.36, y: y + 0.38, w: CD - 0.72, h: 0.48, fontSize: 8.5, color: INK2, lineSpacing: 11 });
    chip(s, tag, cols[0] + 0.36, y + 0.90, 2.05, 0.24, { fs: 7.5, fill: ACC_SOFT, color: ACC, bold: true });
  });

  /* ---------------- column 2: scale ---------------- */
  card(s, cols[1], CY, CD, CH);
  dotLabel(s, "HOW IT SCALES", cols[1] + 0.24, CY + 0.20, 3.4, ACC);

  [["0.74 ms", "median decision"], ["1,357 / s", "decisions per worker"]].forEach(([n, l], i) => {
    const x = cols[1] + 0.24 + i * 1.80;
    txt(s, n, { x, y: CY + 0.48, w: 1.72, h: 0.34, fontSize: 19, bold: true, fontFace: MONO, color: INK, charSpacing: -0.6, valign: "middle" });
    txt(s, l, { x, y: CY + 0.84, w: 1.72, h: 0.18, fontSize: 8, color: INK3, valign: "middle" });
  });

  txt(s, "Workers are stateless. Capacity adds linearly.",
      { x: cols[1] + 0.24, y: CY + 1.14, w: CD - 0.48, h: 0.22, fontSize: 9.5, bold: true, valign: "middle" });

  const BMAX = 21712, BW = 1.82;
  [["1 worker", 1357, false], ["4 workers", 5428, true], ["16 workers", 21712, true]].forEach(([label, v, proj], i) => {
    const y = CY + 1.44 + i * 0.32;
    txt(s, label, { x: cols[1] + 0.24, y, w: 0.95, h: 0.24, fontSize: 8, color: INK2, valign: "middle" });
    s.addShape(pptx.ShapeType.rect, { x: cols[1] + 1.20, y: y + 0.06, w: BW, h: 0.13, fill: { color: LINE } });
    s.addShape(pptx.ShapeType.rect, {
      x: cols[1] + 1.20, y: y + 0.06, w: Math.max(0.05, (v / BMAX) * BW), h: 0.13,
      fill: { color: proj ? ACC_LIGHT : ACC },
    });
    txt(s, v.toLocaleString() + "/s", { x: cols[1] + 3.06, y, w: 0.66, h: 0.24, fontSize: 7.5, fontFace: MONO, color: INK2, align: "right", valign: "middle" });
  });
  txt(s, "solid: measured on one worker.   light: projected from the same engine.",
      { x: cols[1] + 0.24, y: CY + 2.44, w: CD - 0.48, h: 0.18, fontSize: 7, color: INK3, valign: "middle" });

  rule(s, cols[1] + 0.24, CY + 2.72, CD - 0.48);
  eyebrow(s, "SAME INTERFACES, SWAP THE PARTS", cols[1] + 0.24, CY + 2.80, 3.4);

  [
    ["in-process PDP", "OPA / Cedar"],
    ["in-memory counters", "Redis"],
    ["SQLite audit", "Postgres + WORM"],
    ["bearer token", "mTLS / SPIFFE"],
    ["mock rail", "core banking connector"],
    ["one worker", "gateway fleet + LB"],
  ].forEach(([a, b], i) => {
    const y = CY + 3.06 + i * 0.205;
    txt(s, a, { x: cols[1] + 0.24, y, w: 1.55, h: 0.19, fontSize: 8, color: INK3, valign: "middle" });
    txt(s, "→", { x: cols[1] + 1.80, y, w: 0.20, h: 0.19, fontSize: 8, color: ACC, valign: "middle", align: "center" });
    txt(s, b, { x: cols[1] + 2.02, y, w: 1.72, h: 0.19, fontSize: 8, color: INK, bold: true, valign: "middle" });
  });
  txt(s, "No rewrite. The seams were built in from day one.",
      { x: cols[1] + 0.24, y: CY + 4.34, w: CD - 0.48, h: 0.20, fontSize: 8.5, bold: true, color: ACC, valign: "middle" });

  /* ---------------- column 3: economics ---------------- */
  card(s, cols[2], CY, CD, CH);
  dotLabel(s, "UNIT ECONOMICS", cols[2] + 0.24, CY + 0.20, 3.4, ACC);

  s.addShape(pptx.ShapeType.roundRect, { x: cols[2] + 0.24, y: CY + 0.48, w: CD - 0.48, h: 0.62, rectRadius: 0.06, fill: { color: ACC_SOFT }, line: { color: ACC_SOFT } });
  txt(s, "≈ 1¢", { x: cols[2] + 0.38, y: CY + 0.55, w: 1.0, h: 0.34, fontSize: 19, bold: true, color: ACC, fontFace: MONO, valign: "middle" });
  txt(s, "of compute per million\ngoverned decisions †", { x: cols[2] + 1.40, y: CY + 0.54, w: 2.10, h: 0.44, fontSize: 8.5, color: INK, valign: "middle", lineSpacing: 11 });

  eyebrow(s, "WHAT AEGIS CHARGES FOR", cols[2] + 0.24, CY + 1.24, 3.4);
  [
    ["PLATFORM", "$200", "per governed agent, per month"],
    ["ASSURANCE", "5 bps", "on agent-initiated volume on Amex rails"],
  ].forEach(([tag, n, l], i) => {
    const y = CY + 1.50 + i * 0.60;
    s.addShape(pptx.ShapeType.roundRect, { x: cols[2] + 0.24, y, w: CD - 0.48, h: 0.52, rectRadius: 0.06, fill: { color: CARD2 }, line: { color: LINE, width: 0.6 } });
    txt(s, tag, { x: cols[2] + 0.38, y: y + 0.05, w: 1.4, h: 0.16, fontSize: 7, bold: true, color: INK3, charSpacing: 1.2, valign: "middle" });
    txt(s, n, { x: cols[2] + 0.38, y: y + 0.23, w: 0.95, h: 0.22, fontSize: 13, bold: true, fontFace: MONO, color: INK, valign: "middle" });
    txt(s, l, { x: cols[2] + 1.36, y: y + 0.18, w: 2.18, h: 0.30, fontSize: 8, color: INK2, valign: "middle", lineSpacing: 10 });
  });

  eyebrow(s, "ASSURANCE REVENUE, BY GOVERNED VOLUME †", cols[2] + 0.24, CY + 2.80, 3.5, INK2, 8);
  [["$1B", "$0.5M"], ["$10B", "$5M"], ["$50B", "$25M"]].forEach(([v, r], i) => {
    const y = CY + 3.06 + i * 0.28;
    s.addShape(pptx.ShapeType.rect, { x: cols[2] + 0.24, y: y + 0.245, w: CD - 0.48, h: 0.006, fill: { color: LINE } });
    txt(s, v, { x: cols[2] + 0.24, y, w: 1.2, h: 0.24, fontSize: 9, fontFace: MONO, color: INK2, valign: "middle" });
    txt(s, r + " / yr", { x: cols[2] + 1.60, y, w: 1.88, h: 0.24, fontSize: 9, bold: true, fontFace: MONO, color: INK, align: "right", valign: "middle" });
  });

  s.addShape(pptx.ShapeType.roundRect, { x: cols[2] + 0.24, y: CY + 3.92, w: CD - 0.48, h: 0.30, rectRadius: 0.05, fill: { color: CARD2 }, line: { color: LINE, width: 0.6 } });
  txt(s, [
    { text: "250 clients × 40 agents = ", options: { color: INK2 } },
    { text: "$24M platform ARR", options: { color: INK, bold: true } },
  ], { x: cols[2] + 0.36, y: CY + 3.92, w: CD - 0.72, h: 0.30, fontSize: 8.5, valign: "middle" });

  txt(s, "† Illustrative pricing, not a forecast. Compute cost derived from measured throughput on a commodity instance.",
      { x: cols[2] + 0.24, y: CY + 4.28, w: CD - 0.48, h: 0.22, fontSize: 6.5, color: INK3, lineSpacing: 8, valign: "middle" });

  s.addNotes(
    "Three surfaces, ordered by how soon Amex would use them. Surface 1 is internal and available " +
    "now. Surface 2 is the existing commercial spend-controls franchise, pointed at the agents " +
    "doing the spending. Surface 3 is the long game.\n\n" +
    "On scale: 1,357 decisions per second is measured on one worker. Workers hold no state, so " +
    "capacity adds by adding workers, and every production swap sits behind an interface that " +
    "already exists in the code.\n\n" +
    "Say the honest part before a judge asks: pricing is illustrative, the multi-worker figures " +
    "are projections from the measured engine, and the three roadmap items are not built."
  );

  /* ---------------- honesty strip ---------------- */
  rule(s, M, 6.62, CW);
  txt(s, [
    { text: "REAL TODAY   ", options: { bold: true, color: OK, charSpacing: 1.2, fontSize: 8 } },
    { text: "89 tests passing  ·  p50 0.74 ms  ·  12 self-found bypasses replayed and closed  ·  tampering localized to the record", options: { color: INK2 } },
  ], { x: M, y: 6.76, w: 7.2, h: 0.30, fontSize: 8.5, valign: "middle" });
  txt(s, [
    { text: "NAMED ROADMAP   ", options: { bold: true, color: HOLD, charSpacing: 1.2, fontSize: 8 } },
    { text: "anchored signed checkpoints  ·  a live LLM agent  ·  a real payment rail", options: { color: INK2 } },
  ], { x: 7.8, y: 6.76, w: W - M - 7.8, h: 0.30, fontSize: 8.5, align: "right", valign: "middle" });
}

await pptx.writeFile({ fileName: OUT });
console.log("wrote", OUT);
