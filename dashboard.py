#!/usr/bin/env python3
"""Dashboard Panel Steel (stdlib saja). Login password dari .env
DASHBOARD_PASSWORD; kosong/placeholder = dashboard MATI.
Secret (API key Steel, password proxy, cookie, sessionid) tidak
pernah dikirim ke browser: Setting cuma menampilkan status terisi."""
import hmac
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import engine as eng

ENGINE = eng.Engine()
SESSIONS = {}
LOCK = threading.Lock()
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
PORT = int(os.environ.get("DASHBOARD_PORT", "18082"))
BIND = os.environ.get("DASHBOARD_BIND", "0.0.0.0")

HTML = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel Steel</title><style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:12px}
button{background:#2563eb;color:#fff;border:0;border-radius:8px;padding:8px 12px;margin:2px;cursor:pointer}
button.stop{background:#b91c1c}button.abu{background:#374151}
input,textarea,select{background:#1f2937;color:#eee;border:1px solid #4b5563;border-radius:8px;padding:8px;width:100%;box-sizing:border-box;margin:4px 0}
.card{background:#1c1c22;border:1px solid #333;border-radius:12px;padding:12px;margin:8px 0}
.tab button{background:#374151}.tab button.aktif{background:#2563eb}
label{font-size:13px;color:#bbb}.kecil{font-size:12px;color:#999}
</style></head><body>
<h2>Panel Steel</h2>
<div class="tab" id="tabs"></div>
<div id="isi">Memuat...</div>
<script>
let csrf="", data=null, tab="akun";
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function api(path,body){
  const r=await fetch(path,{method:body?"POST":"GET",
    headers:{"Content-Type":"application/json","X-CSRF":csrf},
    body:body?JSON.stringify(body):undefined});
  const j=await r.json(); if(j.csrf)csrf=j.csrf;
  if(j.pesan)alert(j.pesan); return j;
}
async function muat(){data=await api("/api/status");gambar();}
function sisa(ts){if(!ts)return"";let d=Math.max(0,ts-Date.now()/1000);
  return " ("+Math.floor(d/3600)+"j "+Math.floor(d%3600/60)+"m lagi)";}
function kartuAkun(a){
  return `<div class="card"><b>${esc(a.nama)}</b> [${esc(a.status)}]
  ${a.running?"🟢 jalan":"⚪ berhenti"}<br>
  <span class="kecil">balance $${a.balance>=0?a.balance.toFixed(4):"-"} ·
  hari ini ${a.hari_ini}/240 · jam ini ${a.jam_ini}/10 · Q${a.queue} ·
  profile Steel ${a.profile_set?"tersimpan":"belum"} · target ${esc(a.target)}</span><br>
  ${a.info?`<span class="kecil">! ${esc(a.info)}${sisa(a.feedback_until||a.suspend_recheck_at)}</span><br>`:""}
  <button onclick="aksi('start','${esc(a.nama)}')">JALANKAN</button>
  <button class="stop" onclick="aksi('stop','${esc(a.nama)}')">STOP</button>
  <button class="abu" onclick="aksi('reset','${esc(a.nama)}')">RESET PARKIR</button>
  <button class="abu" onclick="if(confirm('Hapus ${esc(a.nama)} dari panel?'))aksi('hapus','${esc(a.nama)}')">HAPUS</button></div>`;
}
function gambar(){
  const tabs=[["akun","Akun"],["feedback","Feedback"],["suspend","Suspend"],
              ["wd","Log WD"],["setting","Setting"]];
  $("tabs").innerHTML=tabs.map(([k,n])=>{
    const c=k==="wd"||k==="setting"?"":" ("+data.accounts.filter(a=>a.tab===k).length+")";
    return `<button class="${tab===k?"aktif":""}" onclick="tab='${k}';gambar()">${n}${c}</button>`;}).join("");
  let h="";
  if(tab==="akun"||tab==="feedback"||tab==="suspend"){
    if(tab==="akun")h+=`<button onclick="aksi('start_all')">JALANKAN SEMUA</button>
      <button class="stop" onclick="aksi('stop_all')">STOP SEMUA</button>
      <div class="card"><b>Tambah / Perbaiki Akun</b>
      <label>1) Username IG</label><input id="f_nama" placeholder="contoh: namakamu123">
      <label>2) Cookie pr.social (export cookie-editor JSON, harus ada token + kd)</label>
      <textarea id="f_cookie" rows="3" placeholder='[{"name":"token","value":"..."},{"name":"kd","value":"..."}]'></textarea>
      <label>3) Sessionid IG (dari Ig Hub / DB acc, untuk inject ke Steel profile)</label>
      <input id="f_sessionid" type="password" placeholder="<<< TEMPEL SESSIONID IG DI SINI >>>">
      <button onclick="tambah()">SIMPAN AKUN</button>
      <div class="kecil">Perbaiki akun lama: isi username sama + sessionid baru,
      parkir Feedback/Suspend otomatis bersih. Cookie/sessionid tidak ditampilkan lagi.</div></div>`;
    const list=data.accounts.filter(a=>a.tab===tab);
    h+=list.length?list.map(kartuAkun).join(""):"<p>Tidak ada akun di tab ini.</p>";
    if(tab!=="akun")h+=`<p class="kecil">Akun di tab ini berhenti total.
      ${tab==="feedback"?"Sesudah cooldown habis, JALANKAN untuk recheck 1x.":
      "Recheck otomatis tiap 1 jam kalau worker jalan; atau RESET PARKIR manual."}</p>`;
  } else if(tab==="wd"){
    h=data.wd_log.length?data.wd_log.map(w=>`<div class="card">
      ${new Date(w.time*1000).toLocaleString("id-ID")} · <b>${esc(w.account)}</b>
      · ${esc(w.status)} · $${w.amount} ${esc(w.wallet_masked)}<br>
      <span class="kecil">${esc(w.message)}</span></div>`).join("")
      :"<p>Belum ada catatan WD. Auto WD jalan sendiri kalau balance &gt; $0.10.</p>";
  } else {
    const s=data.settings;
    h=`<div class="card"><b>Setting</b><br>
    <label>API key Steel ${s.steel_api_key_set?"(sudah tersimpan — kosongkan kalau tidak diganti)":"(BELUM diisi)"}</label>
    <input id="s_steel" type="password" placeholder="<<< ISI API KEY STEEL DI SINI >>>">
    <div class="kecil">Ambil di dashboard steel.dev → API Keys. Tersimpan lokal di
    data/ server ini saja, tidak ditampilkan lagi, jangan kirim lewat chat.</div>
    <label><input type="checkbox" id="s_proxy_on" style="width:auto" ${s.proxy_on?"checked":""}>
    Proxy NYALA (sticky per akun, dipakai Steel sebagai proxyUrl)</label>
    <label>Host proxy</label><input id="s_proxy_host" value="${esc(s.proxy_host)}" placeholder="contoh: 74.81.81.81">
    <label>Port proxy</label><input id="s_proxy_port" type="number" value="${s.proxy_port}">
    <label>Username proxy</label><input id="s_proxy_user" value="${esc(s.proxy_user)}" placeholder="contoh: user__cr.it,tw">
    <label>Password proxy ${s.proxy_pass_set?"(sudah tersimpan — kosongkan kalau tidak diganti)":""}</label>
    <input id="s_proxy_pass" type="password" placeholder="<<< ISI PASSWORD PROXY DI SINI >>>">
    <label><input type="checkbox" id="s_wd" style="width:auto" ${s.wd_auto?"checked":""}>
    Auto WD pr.social (balance &gt; $0.10 langsung withdraw ke wallet terdaftar)</label><br>
    <label>Cap per jam</label><input id="s_jam" type="number" value="${s.max_jam}">
    <label>Cap per 24 jam</label><input id="s_hari" type="number" value="${s.max_hari}">
    <label>Jeda antar aksi (menit)</label><input id="s_jeda" type="number" value="${s.jeda_menit}">
    <button onclick="simpanSetting()">SIMPAN SETTING</button></div>`;
  }
  h+=`<div class="card"><b>Log</b><br>`+data.events.slice(0,20).map(e=>
    `<div class="kecil">${new Date(e.time*1000).toLocaleTimeString("id-ID")} ${esc(e.text)}</div>`).join("")+"</div>";
  $("isi").innerHTML=h;
}
async function aksi(cmd,nama){await api("/api/aksi",{cmd,nama:nama||""});muat();}
async function tambah(){await api("/api/tambah",{nama:$("f_nama").value,
  cookie:$("f_cookie").value,sessionid:$("f_sessionid").value});muat();}
async function simpanSetting(){await api("/api/setting",{
  steel_api_key:$("s_steel").value,proxy_on:$("s_proxy_on").checked,
  proxy_host:$("s_proxy_host").value,proxy_port:+$("s_proxy_port").value,
  proxy_user:$("s_proxy_user").value,proxy_pass:$("s_proxy_pass").value,
  wd_auto:$("s_wd").checked,max_jam:+$("s_jam").value,
  max_hari:+$("s_hari").value,jeda_menit:+$("s_jeda").value});muat();}
muat();setInterval(()=>{if(!document.querySelector("textarea:focus,input:focus"))muat();},10000);
</script></body></html>"""

LOGIN = """<!doctype html><html lang="id"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login Panel Steel</title><body style="font-family:system-ui;background:#111;color:#eee;padding:20px">
<h2>Panel Steel</h2><form method="post" action="/login">
<label>Password dashboard<br><input type="password" name="password" autofocus
style="padding:10px;border-radius:8px;width:100%;max-width:320px"></label><br><br>
<button style="background:#2563eb;color:#fff;border:0;border-radius:8px;padding:10px 16px">MASUK</button>
</form></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _kirim(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _session(self):
        cookie = self.headers.get("Cookie") or ""
        for bagian in cookie.split(";"):
            if "=" in bagian:
                k, v = bagian.strip().split("=", 1)
                if k == "panel_steel":
                    with LOCK:
                        s = SESSIONS.get(v)
                        if s and time.time() - s["created"] < 7 * 86400:
                            return v, s
        return None, None

    def do_GET(self):
        path = urlparse(self.path).path
        token, sess = self._session()
        if path == "/api/status":
            if not sess:
                return self._kirim(401, json.dumps({"pesan": "login dulu"}))
            out = ENGINE.public_status()
            out["csrf"] = sess["csrf"]
            return self._kirim(200, json.dumps(out))
        if not sess:
            return self._kirim(200, LOGIN, "text/html; charset=utf-8")
        return self._kirim(200, HTML, "text/html; charset=utf-8")

    def do_POST(self):
        path = urlparse(self.path).path
        panjang = int(self.headers.get("Content-Length") or 0)
        if panjang > 512 * 1024:
            return self._kirim(413, json.dumps({"pesan": "terlalu besar"}))
        raw = self.rfile.read(panjang) if panjang else b""
        if path == "/login":
            form = parse_qs(raw.decode(errors="ignore"))
            pw = (form.get("password") or [""])[0]
            if PASSWORD and hmac.compare_digest(pw, PASSWORD):
                token = secrets.token_urlsafe(32)
                with LOCK:
                    SESSIONS[token] = {"csrf": secrets.token_urlsafe(24),
                                       "created": time.time()}
                return self._kirim(302, b"", headers={
                    "Location": "/",
                    "Set-Cookie": f"panel_steel={token}; HttpOnly; "
                                  "SameSite=Lax; Path=/; Max-Age=604800"})
            time.sleep(1)
            return self._kirim(401, "Password salah. <a href='/'>Coba lagi</a>",
                               "text/html; charset=utf-8")
        token, sess = self._session()
        if not sess or not hmac.compare_digest(
                self.headers.get("X-CSRF") or "", sess["csrf"]):
            return self._kirim(401, json.dumps({"pesan": "sesi/CSRF tidak valid"}))
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            return self._kirim(400, json.dumps({"pesan": "JSON tidak valid"}))
        try:
            if path == "/api/tambah":
                a = ENGINE.add_account(body.get("nama"), body.get("cookie"),
                                       body.get("sessionid"))
                pesan = f"[{a['nama']}] tersimpan ({eng.account_state(a)})."
            elif path == "/api/aksi":
                cmd, nama = body.get("cmd"), body.get("nama") or ""
                pesan = {"start": lambda: ENGINE.start(nama),
                         "stop": lambda: ENGINE.stop(nama),
                         "start_all": ENGINE.start_all,
                         "stop_all": ENGINE.stop_all,
                         "hapus": lambda: ENGINE.delete_account(nama),
                         "reset": lambda: ENGINE.reset_parkir(nama),
                         }.get(cmd, lambda: "perintah tidak dikenal")()
            elif path == "/api/setting":
                s = ENGINE.store.settings
                if str(body.get("steel_api_key") or "").strip():
                    s["steel_api_key"] = str(body["steel_api_key"]).strip()
                if str(body.get("proxy_pass") or "").strip():
                    s["proxy_pass"] = str(body["proxy_pass"]).strip()
                s["proxy_on"] = bool(body.get("proxy_on"))
                s["proxy_host"] = str(body.get("proxy_host") or "").strip()
                s["proxy_user"] = str(body.get("proxy_user") or "").strip()
                s["wd_auto"] = bool(body.get("wd_auto"))
                for k, lo, hi in (("proxy_port", 1, 65535), ("max_jam", 1, 100),
                                  ("max_hari", 1, 1000), ("jeda_menit", 0, 120)):
                    try:
                        s[k] = max(lo, min(hi, int(body.get(k))))
                    except (TypeError, ValueError):
                        pass
                ENGINE.store.save()
                pesan = ("Setting tersimpan. API key Steel "
                         + ("sudah terisi." if s["steel_api_key"]
                            else "BELUM diisi."))
            else:
                return self._kirim(404, json.dumps({"pesan": "tidak ketemu"}))
        except ValueError as e:
            pesan = str(e)
        return self._kirim(200, json.dumps({"pesan": pesan}))


def main():
    if not PASSWORD or "ISI_PASSWORD" in PASSWORD:
        print("DASHBOARD_PASSWORD belum diisi di .env — dashboard MATI. "
              "Jalankan ./install.sh dulu.")
        raise SystemExit(1)
    print(f"Panel Steel jalan di http://{BIND}:{PORT}")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
