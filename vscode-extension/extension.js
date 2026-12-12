// Israel Plus preview: a status-bar button that runs preview.py and shows the result,
// lets you edit the messages, and deploys (deploy.py) only after you confirm.
const vscode = require("vscode");
const cp = require("child_process");
const fs = require("fs");
const path = require("path");

let panel = null;
let running = null;

function root() {
  const f = vscode.workspace.workspaceFolders || [];
  const hit = f.find(w => fs.existsSync(path.join(w.uri.fsPath, "preview.py")));
  return hit ? hit.uri.fsPath : null;
}

function activate(context) {
  const item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  item.text = "$(broadcast) תצוגה מקדימה";
  item.tooltip = "ישראל פלוס: לראות את השינויים לפני שהם מגיעים לצופים";
  item.command = "israelPlus.preview";
  item.show();
  context.subscriptions.push(item,
    vscode.commands.registerCommand("israelPlus.preview", () => openPanel(context)),
    // The desktop shortcut opens vscode://albilia.israel-plus-preview/open
    vscode.window.registerUriHandler({ handleUri: () => openPanel(context) }));
}

function send(msg) {
  if (panel) panel.webview.postMessage(msg);
}

function run(script, args, onLine) {
  const dir = root();
  return new Promise(resolve => {
    const py = process.platform === "win32" ? "python" : "python3";
    const p = cp.spawn(py, [script, ...args], {
      cwd: dir, env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" }
    });
    running = p;
    let buf = "";
    const feed = chunk => {
      buf += chunk.toString("utf8");
      const lines = buf.split(/\r?\n/);
      buf = lines.pop();
      lines.forEach(l => l && onLine(l));
    };
    p.stdout.on("data", feed);
    p.stderr.on("data", feed);
    p.on("error", e => { onLine("! " + e.message); });
    p.on("close", code => { if (buf) onLine(buf); running = null; resolve(code); });
  });
}

function loadData() {
  const dir = root();
  const file = path.join(dir, "preview", "data.json");
  if (!fs.existsSync(file)) return null;
  const data = JSON.parse(fs.readFileSync(file, "utf8"));
  data.generatedAt = fs.statSync(file).mtime.toISOString();
  if (data.message_png && fs.existsSync(data.message_png)) {
    data.messageImg = panel.webview.asWebviewUri(vscode.Uri.file(data.message_png)).toString()
      + "?t=" + Date.now();
  }
  return data;
}

function readMessages() {
  return JSON.parse(fs.readFileSync(path.join(root(), "messages.json"), "utf8"));
}

async function preview() {
  if (running) return;
  send({ type: "busy", text: "מכין תצוגה מקדימה… (כחצי דקה)" });
  const code = await run("preview.py", [], line => send({ type: "line", line }));
  if (code === 0) send({ type: "data", data: loadData(), messages: readMessages() });
  else send({ type: "error", text: "התצוגה נכשלה. הפרטים ביומן למטה." });
}

async function deploy(note) {
  if (running) return;
  const ok = await vscode.window.showWarningMessage(
    "לפרוס עכשיו? השינויים יישלחו לגיטהאב, והפלייליסט בדרופבוקס יתעדכן אצל כל הצופים תוך כ-3 דקות.",
    { modal: true }, "פרוס לצופים");
  if (ok !== "פרוס לצופים") return send({ type: "idle" });
  send({ type: "busy", text: "פורס…" });
  const code = await run("deploy.py", [note || "עדכון מהתצוגה המקדימה"], line => send({ type: "line", line }));
  send(code === 0 ? { type: "deployed" } : { type: "error", text: "הפריסה נכשלה. הפרטים ביומן למטה." });
}

function openPanel(context) {
  if (!root()) {
    vscode.window.showErrorMessage("לא נמצאה תיקיית ישראל פלוס (preview.py) בחלון הזה.");
    return;
  }
  if (panel) { panel.reveal(); return; }
  panel = vscode.window.createWebviewPanel("israelPlusPreview", "תצוגה מקדימה · ישראל פלוס",
    vscode.ViewColumn.Active, {
      enableScripts: true, retainContextWhenHidden: true,
      localResourceRoots: [vscode.Uri.file(path.join(root(), "preview"))]
    });
  panel.iconPath = new vscode.ThemeIcon("broadcast");
  const nonce = Math.random().toString(36).slice(2) + Date.now().toString(36);
  const html = fs.readFileSync(path.join(context.extensionPath, "media", "view.html"), "utf8")
    .replace(/__NONCE__/g, nonce).replace(/__CSP__/g, panel.webview.cspSource);
  panel.webview.html = html;
  panel.onDidDispose(() => { panel = null; });
  panel.webview.onDidReceiveMessage(async m => {
    if (m.type === "ready") {
      const data = loadData();
      send({ type: "init", data, messages: readMessages() });
      if (!data) preview();
    } else if (m.type === "save") {
      fs.writeFileSync(path.join(root(), "messages.json"), JSON.stringify(m.messages, null, 2) + "\n", "utf8");
      preview();
    } else if (m.type === "refresh") {
      preview();
    } else if (m.type === "deploy") {
      deploy(m.note);
    } else if (m.type === "open") {
      vscode.env.openExternal(vscode.Uri.parse(m.url));
    }
  });
}

function deactivate() {
  if (running) running.kill();
}

module.exports = { activate, deactivate };
