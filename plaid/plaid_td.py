#!/usr/bin/env python3
"""
Connect TD Direct Investing via Plaid and export holdings/transactions.
Standard library only. Your keys and access tokens stay on this computer.

Usage:
  python3 plaid_td.py link    # opens browser -> Plaid Link -> log in to TD yourself
  python3 plaid_td.py fetch   # downloads holdings + transactions into ./output/
"""
import json, os, sys, ssl, stat, webbrowser, datetime, urllib.request, urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(HERE, ".env")
TOKENS_FILE = os.path.join(HERE, ".plaid_tokens.json")
OUT_DIR = os.path.join(HERE, "output")
PORT = 8765


def load_env():
    if not os.path.exists(ENV_FILE):
        sys.exit("找不到 .env 文件。请复制 env.example 为 .env 并填入 PLAID_CLIENT_ID 和 PLAID_SECRET。")
    env = {}
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("PLAID_CLIENT_ID", "PLAID_SECRET"):
        if not env.get(k) or env[k].startswith("your_"):
            sys.exit(f".env 中缺少 {k}")
    env.setdefault("PLAID_ENV", "production")
    return env


ENV = load_env()
BASE = f"https://{ENV['PLAID_ENV']}.plaid.com"


def plaid(path, body):
    body = dict(body, client_id=ENV["PLAID_CLIENT_ID"], secret=ENV["PLAID_SECRET"])
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        err = json.load(e)
        raise RuntimeError(f"{err.get('error_code')}: {err.get('error_message')}")
    except urllib.error.URLError as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            sys.exit("SSL 证书错误：请在 Finder 打开 /Applications/Python 3.x/ 并双击 'Install Certificates.command' 后重试。")
        raise


def load_tokens():
    if os.path.exists(TOKENS_FILE):
        with open(TOKENS_FILE) as f:
            return json.load(f)
    return []


def save_tokens(tokens):
    with open(TOKENS_FILE, "w") as f:
        json.dump(tokens, f, indent=2)
    os.chmod(TOKENS_FILE, stat.S_IRUSR | stat.S_IWUSR)  # 600


PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>连接 TD（Plaid）</title>
<style>body{font-family:-apple-system,sans-serif;max-width:560px;margin:80px auto;padding:0 20px;line-height:1.6}
button{font-size:16px;padding:12px 22px;border-radius:8px;border:0;background:#111;color:#fff;cursor:pointer}
#s{margin-top:20px;white-space:pre-wrap}</style></head><body>
<h2>连接 TD Direct Investing</h2>
<p>点击下方按钮，在 Plaid 窗口中搜索 <b>TD Direct Investing</b>（或 TD Canada Trust / TD WebBroker），然后用你自己的 TD 账号登录并授权。</p>
<button id="b">开始连接</button><div id="s"></div>
<script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
<script>
const s=document.getElementById('s');
const h=Plaid.create({token:"__LINK_TOKEN__",
 onSuccess:(pt,md)=>{s.textContent='正在保存连接…';
  fetch('/exchange',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({public_token:pt,institution:md.institution,accounts:md.accounts})})
  .then(r=>r.json()).then(j=>{s.textContent=j.ok?('✅ 已连接：'+j.institution+'\\n账户数：'+j.accounts+'\\n\\n可以关闭此页面，回到终端按 Ctrl+C，然后运行：python3 plaid_td.py fetch'):('❌ 失败：'+j.error)})},
 onExit:(err,md)=>{if(err)s.textContent='❌ '+err.error_code+'：'+err.display_message+'\\n'+(err.error_message||'')}});
document.getElementById('b').onclick=()=>h.open();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path != "/":
            return self._send(404, "not found", "text/plain")
        try:
            lt = plaid("/link/token/create", {
                "client_name": "My Portfolio Monitor",
                "language": "en",
                "country_codes": ["CA"],
                "user": {"client_user_id": "portfolio-owner"},
                "products": ["investments"],
            })["link_token"]
            self._send(200, PAGE.replace("__LINK_TOKEN__", lt), "text/html; charset=utf-8")
        except Exception as e:
            self._send(500, f"创建 link token 失败：{e}", "text/plain; charset=utf-8")

    def do_POST(self):
        if self.path != "/exchange":
            return self._send(404, "not found", "text/plain")
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        try:
            r = plaid("/item/public_token/exchange", {"public_token": data["public_token"]})
            inst = (data.get("institution") or {}).get("name", "unknown")
            tokens = [t for t in load_tokens() if t["item_id"] != r["item_id"]]
            tokens.append({"institution": inst, "item_id": r["item_id"],
                           "access_token": r["access_token"],
                           "linked_at": datetime.datetime.now().isoformat(timespec="seconds")})
            save_tokens(tokens)
            print(f"✅ 已连接 {inst}（{len(data.get('accounts', []))} 个账户）。按 Ctrl+C 退出，然后运行 fetch。")
            self._send(200, json.dumps({"ok": True, "institution": inst,
                                        "accounts": len(data.get("accounts", []))}), "application/json")
        except Exception as e:
            self._send(200, json.dumps({"ok": False, "error": str(e)}), "application/json")


def cmd_link():
    url = f"http://localhost:{PORT}/"
    srv = HTTPServer(("127.0.0.1", PORT), Handler)
    print(f"已在 {url} 启动，正在打开浏览器…（完成后按 Ctrl+C 退出）")
    webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")


def cmd_fetch():
    tokens = load_tokens()
    if not tokens:
        sys.exit("还没有连接任何账户，请先运行：python3 plaid_td.py link")
    os.makedirs(OUT_DIR, exist_ok=True)
    today = datetime.date.today()
    start = today - datetime.timedelta(days=730)
    for t in tokens:
        tag = t["institution"].replace(" ", "_")
        h = plaid("/investments/holdings/get", {"access_token": t["access_token"]})
        txs, offset, total = [], 0, None
        while total is None or offset < total:
            r = plaid("/investments/transactions/get", {
                "access_token": t["access_token"],
                "start_date": start.isoformat(), "end_date": today.isoformat(),
                "options": {"count": 500, "offset": offset}})
            total = r["total_investment_transactions"]
            txs += r["investment_transactions"]
            offset += len(r["investment_transactions"])
            if not r["investment_transactions"]:
                break
        out = {"institution": t["institution"], "fetched_at": datetime.datetime.now().isoformat(timespec="seconds"),
               "accounts": h["accounts"], "holdings": h["holdings"], "securities": h["securities"],
               "investment_transactions": txs}
        fn = os.path.join(OUT_DIR, f"{tag}_{today.isoformat()}.json")
        with open(fn, "w") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        print(f"✅ {t['institution']}: {len(h['accounts'])} 个账户, {len(h['holdings'])} 个持仓, {len(txs)} 条交易 → {fn}")
    print("\n完成。把 output 文件夹里的 JSON 文件拖进与 Claude 的对话即可。")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "link":
        cmd_link()
    elif cmd == "fetch":
        cmd_fetch()
    else:
        print(__doc__)
