#!/usr/bin/env python3
"""Dashboard Panel Steel — UI+fitur Panel Tugas, mesin Steel profile.
Login password .env DASHBOARD_PASSWORD. Secret tidak dikirim ke browser
kecuali file export (reauth password, tanpa API key/password proxy)."""
import hmac, json, os, secrets, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, unquote
import engine as eng

ENGINE = eng.Engine(); SESSIONS = {}; LOCK = threading.Lock()
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
PORT = int(os.environ.get("DASHBOARD_PORT", "18082"))
BIND = os.environ.get("DASHBOARD_BIND", "0.0.0.0")

HTML = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel Steel</title><style>
:root{--bg:#0b0f17;--panel:#151c2a;--line:#26324a;--txt:#e8edf7;--mut:#93a2bd;--blue:#2563eb;--red:#b91c1c;--grn:#16a34a}
*{box-sizing:border-box}body{font-family:system-ui,sans-serif;background:var(--bg);color:var(--txt);margin:0;padding:14px 14px 110px}
button{background:#2a3852;color:#fff;border:0;border-radius:9px;padding:9px 13px;margin:2px;cursor:pointer;font-weight:600}
button.on,button.primary{background:var(--blue)}button.stop{background:var(--red)}button.jalan{background:var(--grn)}
input,textarea,select{background:#0f1624;color:var(--txt);border:1px solid var(--line);border-radius:9px;padding:9px;width:100%;margin:4px 0 10px}
.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px;margin:10px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px}
.stat b{font-size:24px;display:block}.k{color:var(--mut);font-size:12px;text-transform:uppercase}
.tabs{position:sticky;top:0;background:var(--bg);padding:8px 0;z-index:5;overflow-x:auto;white-space:nowrap}
label{font-size:13px;color:var(--mut)}.kecil{font-size:12px;color:var(--mut)}
.bar{height:8px;background:#0f1624;border-radius:99px;overflow:hidden}.bar i{display:block;height:100%;background:var(--blue)}
.controls{position:fixed;left:0;right:0;bottom:0;background:#0d1422;border-top:1px solid var(--line);padding:10px;text-align:center;z-index:9}
.controls button{padding:12px 16px}.warn{color:#fbbf24;font-size:13px}
h1{margin:4px 0}h2{margin:6px 0}
</style></head><body>
<h1>Panel Steel</h1><div class="kecil">Mesin Steel profile · UI Panel Tugas</div>
<div class="stats" id="stats"></div>
<nav class="tabs" id="tabs"></nav><div id="isi">Memuat...</div>
<div class="controls">
<button class="jalan" onclick="aksi('start_all')">▶ JALANKAN SEMUA</button>
<button onclick="aksi('start_ulang')">↻ JALANKAN ULANG</button>
<button class="stop" onclick="aksi('stop_all')">■ STOP SEMUA</button></div>
<script>
let csrf="",data=null,tab="akun",cari="",wdFilter="semua";
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function api(path,body){const r=await fetch(path,{method:body?"POST":"GET",
 headers:{"Content-Type":"application/json","X-CSRF":csrf},body:body?JSON.stringify(body):undefined});
 const j=await r.json().catch(()=>({}));if(j.csrf)csrf=j.csrf;if(j.pesan)alert(j.pesan);return j;}
async function muat(){data=await api("/api/status");gambar();}
function sisa(ts){if(!ts)return"";let d=Math.max(0,ts-Date.now()/1000);
 return " ("+Math.floor(d/3600)+"j "+Math.floor(d%3600/60)+"m lagi)";}
function kartu(a){
 const pct=Math.min(100,a.hari_ini/(data.settings.max_hari||240)*100);
 return `<div class="card"><b>${esc(a.nama)}</b> [${esc(a.status)}] ${a.running?"🟢 jalan":"⚪ berhenti"}<br>
 <span class="kecil">Saldo $${a.balance>=0?a.balance.toFixed(4):"-"} · Antrean Q${a.queue} · Disetujui ${a.approved>=0?a.approved:"-"} · target ${esc(a.target)}</span>
 <div class="kecil">Hari ini ${a.hari_ini}/${data.settings.max_hari} · Jam ini ${a.jam_ini}/${data.settings.max_jam}</div>
 <div class="bar"><i style="width:${pct}%"></i></div>
 <div class="kecil">🌐 IP proxy: ${a.proxy_ip?esc(a.proxy_ip):(a.proxy_on?"belum dicek":"proxy mati")} · profile Steel ${a.profile_set?"tersimpan":"belum"}</div>
 ${a.info?`<div class="warn">! ${esc(a.info)}${sisa(a.feedback_until||a.suspend_recheck_at||a.rest_until)}</div>`:""}
 ${a.running?`<button class="stop" onclick="aksi('stop','${esc(a.nama)}')">STOP AKUN</button>`
  :`<button class="jalan" onclick="aksi('start','${esc(a.nama)}')">${a.tab==="akun"?"▶ JALANKAN AKUN":"COBA LAGI"}</button>`}
 <button onclick="aksi('ganti_ip','${esc(a.nama)}')">🌐 GANTI IP</button>
 <button onclick="aksi('reset','${esc(a.nama)}')">RESET PARKIR</button>
 <button onclick="if(confirm('Hapus ${esc(a.nama)}?'))aksi('hapus','${esc(a.nama)}')">HAPUS</button></div>`;}
function gambar(){
 const st=data.stats;
 $("stats").innerHTML=[["Saldo total","$"+st.saldo],["Akun",st.total],["Aktif",st.aktif],
  ["Feedback",st.feedback],["Suspend",st.suspend]].map(([k,v])=>
  `<div class="stat"><span class="k">${k}</span><b>${v}</b></div>`).join("");
 const tabs=[["akun","Akun"],["feedback","Feedback"],["suspend","Suspend"],["wd","Log WD"],["riwayat","Riwayat"],["setting","Setting"]];
 $("tabs").innerHTML=tabs.map(([k,n])=>{const c=["akun","feedback","suspend"].includes(k)?
   " ("+data.accounts.filter(a=>a.tab===k).length+")":"";
  return `<button class="${tab===k?"on":""}" onclick="tab='${k}';gambar()">${n}${c}</button>`;}).join("");
 let h="";
 if(["akun","feedback","suspend"].includes(tab)){
  if(tab==="akun")h+=`<input placeholder="Cari akun..." value="${esc(cari)}" oninput="cari=this.value;gambarAkun()">
   <div id="daftar"></div>`;
  else{const list=data.accounts.filter(a=>a.tab===tab);
   h+=`<div class="panel"><h2>${tab==="feedback"?"Feedback":"Suspend"}</h2><p class="kecil">${tab==="feedback"?
    "Berhenti total sampai cooldown habis, lalu recheck 1x. COBA LAGI melewati cooldown.":
    "Berhenti total, recheck otomatis tiap 1 jam. Tetap kena = perbaiki manual di Ig Hub."}</p></div>
    <div class="grid">${list.map(kartu).join("")||"<p>Tidak ada akun.</p>"}</div>`;}
 }else if(tab==="wd"){
  const list=data.wd_log.filter(w=>wdFilter==="semua"||w.status===wdFilter);
  h=`<div class="panel"><h2>Log Withdraw</h2><p class="kecil">Auto WD saldo &gt; $0.10, wallet tersamar.</p>
  ${["semua","submitted","repeated","error","unknown"].map(f=>`<button class="${wdFilter===f?"on":""}" onclick="wdFilter='${f}';gambar()">${f}</button>`).join("")}
  <button onclick="exportWd()">EXPORT LOG WD</button></div>`+
  (list.map(w=>`<div class="card">${new Date(w.time*1000).toLocaleString("id-ID")} · <b>${esc(w.account)}</b> · ${esc(w.status)} · $${w.amount} ${esc(w.wallet_masked)}<br><span class="kecil">${esc(w.message)}</span></div>`).join("")||"<p>Belum ada WD.</p>");
 }else if(tab==="riwayat"){
  h=`<div class="panel"><h2>Riwayat</h2>`+data.events.map(e=>
   `<div class="kecil">${new Date(e.time*1000).toLocaleString("id-ID")} ${esc(e.text)}</div>`).join("")+"</div>";
 }else{
  const s=data.settings;
  h=`<div class="panel"><h2>Tambah / Perbaiki Akun</h2>
  <label>1) Username IG</label><input id="f_nama" placeholder="contoh: namakamu123">
  <label>2) Cookie pr.social (cookie-editor JSON, token + kd; kosongkan kalau perbaiki akun lama)</label>
  <textarea id="f_cookie" rows="3"></textarea>
  <label>3) Sessionid IG (Ig Hub)</label>
  <input id="f_sessionid" type="password" placeholder="<<< TEMPEL SESSIONID IG DI SINI >>>">
  <button class="primary" onclick="tambah()">SIMPAN AKUN</button></div>
  <div class="panel"><h2>Backup Semua Akun</h2>
  <p class="warn">File export = akses login semua akun, jangan kirim ke siapa pun. API key Steel & password proxy tidak ikut.</p>
  <button onclick="exportAkun()">EXPORT SEMUA AKUN</button>
  <label>Import file backup<input id="imp_file" type="file" accept=".json"></label>
  <button onclick="importAkun()">IMPORT FILE ITU</button></div>
  <div class="panel"><h2>Setting</h2>
  <label>API key Steel ${s.steel_api_key_set?"(sudah tersimpan, kosongkan kalau tidak diganti)":"(BELUM diisi)"}</label>
  <input id="s_steel" type="password" placeholder="<<< ISI API KEY STEEL DI SINI >>>">
  <label>Paralel akun (aksi Steel bareng)</label><input id="s_paralel" type="number" min="1" max="50" value="${s.paralel}">
  <label>Cap per jam</label><input id="s_jam" type="number" value="${s.max_jam}">
  <label>Cap per 24 jam</label><input id="s_hari" type="number" value="${s.max_hari}">
  <label>Jeda antar aksi (menit)</label><input id="s_jeda" type="number" value="${s.jeda_menit}">
  <label><input type="checkbox" id="s_wd" style="width:auto" ${s.wd_auto?"checked":""}> Auto WD &gt; $0.10</label><br>
  <label><input type="checkbox" id="s_proxy_on" style="width:auto" ${s.proxy_on?"checked":""}> Proxy NYALA (sticky per akun)</label>
  <label>Host proxy</label><input id="s_proxy_host" value="${esc(s.proxy_host)}">
  <label>Port proxy</label><input id="s_proxy_port" type="number" value="${s.proxy_port}">
  <label>Username proxy</label><input id="s_proxy_user" value="${esc(s.proxy_user)}">
  <label>Password proxy ${s.proxy_pass_set?"(sudah tersimpan)":""}</label>
  <input id="s_proxy_pass" type="password" placeholder="<<< ISI PASSWORD PROXY DI SINI >>>">
  <button class="primary" onclick="simpanSetting()">SIMPAN SETTING</button>
  <button onclick="tesProxy()">SIMPAN + TES PROXY</button></div>`;
 }
 $("isi").innerHTML=h; if(tab==="akun")gambarAkun();
}
function gambarAkun(){const list=data.accounts.filter(a=>a.tab==="akun"&&
 a.nama.toLowerCase().includes(cari.toLowerCase()));
 $("daftar").innerHTML=`<div class="grid">${list.map(kartu).join("")||"<p>Tidak ada akun.</p>"}</div>`;}
async function aksi(cmd,nama){await api("/api/aksi",{cmd,nama:nama||""});muat();}
async function tambah(){await api("/api/tambah",{nama:$("f_nama").value,
 cookie:$("f_cookie").value,sessionid:$("f_sessionid").value});muat();}
function settingBody(){return{steel_api_key:$("s_steel").value,paralel:+$("s_paralel").value,
 max_jam:+$("s_jam").value,max_hari:+$("s_hari").value,jeda_menit:+$("s_jeda").value,
 wd_auto:$("s_wd").checked,proxy_on:$("s_proxy_on").checked,proxy_host:$("s_proxy_host").value,
 proxy_port:+$("s_proxy_port").value,proxy_user:$("s_proxy_user").value,proxy_pass:$("s_proxy_pass").value};}
async function simpanSetting(){await api("/api/setting",settingBody());muat();}
async function tesProxy(){await api("/api/proxy-save-test",settingBody());muat();}
async function unduh(path,nama,pw){const r=await fetch(path,{method:"POST",
 headers:{"Content-Type":"application/json","X-CSRF":csrf},body:JSON.stringify({reauth_password:pw||""})});
 if(!r.ok){alert("Gagal ("+r.status+")");return;}
 const b=await r.blob(),a=document.createElement("a");a.href=URL.createObjectURL(b);
 a.download=nama;a.click();}
async function exportAkun(){const pw=prompt("Password dashboard buat export:");if(pw)unduh("/api/export","panel-steel-backup.json",pw);}
async function exportWd(){unduh("/api/wd-log/export","panel-steel-wd-log.json","");}
async function importAkun(){const f=$("imp_file").files[0];if(!f)return alert("Pilih file dulu");
 const pw=prompt("Password dashboard buat import:");if(!pw)return;
 await api("/api/import",{text:await f.text(),reauth_password:pw});muat();}
muat();setInterval(()=>{if(!document.querySelector("textarea:focus,input:focus"))muat();},5000);
</script></body></html>"""

LOGIN = """<!doctype html><html lang="id"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login Panel Steel</title><body style="font-family:system-ui;background:#0b0f17;color:#eee;padding:20px">
<h2>Panel Steel</h2><form method="post" action="/login">
<label>Password dashboard<br><input type="password" name="password" autofocus
style="padding:10px;border-radius:8px;width:100%;max-width:320px"></label><br><br>
<button style="background:#2563eb;color:#fff;border:0;border-radius:8px;padding:10px 16px">MASUK</button>
</form></body></html>"""

def apply_setting(body):
    s = ENGINE.store.settings
    if str(body.get("steel_api_key") or "").strip():
        s["steel_api_key"] = str(body["steel_api_key"]).strip()
    if str(body.get("proxy_pass") or "").strip():
        s["proxy_pass"] = str(body["proxy_pass"]).strip()
    s["proxy_on"] = bool(body.get("proxy_on")); s["wd_auto"] = bool(body.get("wd_auto"))
    s["proxy_host"] = str(body.get("proxy_host") or "").strip()
    s["proxy_user"] = str(body.get("proxy_user") or "").strip()
    for k, lo, hi in (("proxy_port",1,65535),("max_jam",1,100),("max_hari",1,1000),
                      ("jeda_menit",0,120),("paralel",1,50)):
        try: s[k] = max(lo, min(hi, int(body.get(k))))
        except (TypeError, ValueError): pass
    ENGINE.store.save()
    return ("Setting tersimpan. API key Steel " +
            ("sudah terisi." if s["steel_api_key"] else "BELUM diisi."))

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _kirim(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(data)
    def _session(self):
        for bagian in (self.headers.get("Cookie") or "").split(";"):
            if "=" in bagian:
                k, v = bagian.strip().split("=", 1)
                if k == "panel_steel":
                    with LOCK:
                        s = SESSIONS.get(v)
                        if s and time.time() - s["created"] < 7*86400: return v, s
        return None, None
    def do_GET(self):
        path = urlparse(self.path).path; token, sess = self._session()
        if path == "/api/status":
            if not sess: return self._kirim(401, json.dumps({"pesan":"login dulu"}))
            out = ENGINE.public_status(); out["csrf"] = sess["csrf"]
            return self._kirim(200, json.dumps(out))
        if not sess: return self._kirim(200, LOGIN, "text/html; charset=utf-8")
        return self._kirim(200, HTML, "text/html; charset=utf-8")
    def do_POST(self):
        path = urlparse(self.path).path
        panjang = int(self.headers.get("Content-Length") or 0)
        if panjang > 32*1024*1024: return self._kirim(413, json.dumps({"pesan":"terlalu besar"}))
        raw = self.rfile.read(panjang) if panjang else b""
        if path == "/login":
            pw = (parse_qs(raw.decode(errors="ignore")).get("password") or [""])[0]
            if PASSWORD and hmac.compare_digest(pw, PASSWORD):
                token = secrets.token_urlsafe(32)
                with LOCK: SESSIONS[token] = {"csrf":secrets.token_urlsafe(24),"created":time.time()}
                return self._kirim(302, b"", headers={"Location":"/",
                    "Set-Cookie":f"panel_steel={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age=604800"})
            time.sleep(1)
            return self._kirim(401, "Password salah. <a href='/'>Coba lagi</a>", "text/html; charset=utf-8")
        token, sess = self._session()
        if not sess or not hmac.compare_digest(self.headers.get("X-CSRF") or "", sess["csrf"]):
            return self._kirim(401, json.dumps({"pesan":"sesi/CSRF tidak valid"}))
        try: body = json.loads(raw or b"{}")
        except Exception: return self._kirim(400, json.dumps({"pesan":"JSON tidak valid"}))
        reauth = bool(PASSWORD) and hmac.compare_digest(
            str(body.get("reauth_password") or ""), PASSWORD)
        try:
            if path == "/api/tambah":
                a = ENGINE.add_account(body.get("nama"), body.get("cookie"), body.get("sessionid"))
                pesan = f"[{a['nama']}] tersimpan ({eng.account_state(a)})."
            elif path == "/api/aksi":
                cmd, nama = body.get("cmd"), body.get("nama") or ""
                pesan = {"start":lambda:ENGINE.start(nama),"stop":lambda:ENGINE.stop(nama),
                         "start_all":ENGINE.start_all,"start_ulang":ENGINE.start_ulang,
                         "stop_all":ENGINE.stop_all,"hapus":lambda:ENGINE.delete_account(nama),
                         "reset":lambda:ENGINE.reset_parkir(nama),
                         "ganti_ip":lambda:ENGINE.ganti_ip(nama),
                         }.get(cmd, lambda:"perintah tidak dikenal")()
            elif path == "/api/setting":
                pesan = apply_setting(body)
            elif path == "/api/proxy-save-test":
                apply_setting(body)
                import requests
                url = eng.proxy_url(ENGINE.store.settings, "tes")
                if not url: pesan = "Proxy mati/belum lengkap, tes dilewati."
                else:
                    try:
                        r = requests.get("https://api.ipify.org",
                            proxies={"http":url,"https":url}, timeout=20)
                        pesan = f"Tes proxy OK, IP keluar {eng.valid_ip(r.text) or r.text[:40]}"
                    except Exception as e: pesan = f"Tes proxy GAGAL: {type(e).__name__}"
            elif path == "/api/export":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password salah"}))
                ENGINE.store.log("Export semua akun dari dashboard.")
                return self._kirim(200, json.dumps(ENGINE.export_data(), indent=1),
                    headers={"Content-Disposition":"attachment; filename=panel-steel-backup.json"})
            elif path == "/api/wd-log/export":
                return self._kirim(200, json.dumps(list(reversed(ENGINE.store.wd_log)), indent=1),
                    headers={"Content-Disposition":"attachment; filename=panel-steel-wd-log.json"})
            elif path == "/api/import":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password salah"}))
                baru, ganti = ENGINE.import_data(body.get("text") or "")
                pesan = f"Import OK: {baru} akun baru, {ganti} diganti. API key lama dipertahankan."
            else:
                return self._kirim(404, json.dumps({"pesan":"tidak ketemu"}))
        except ValueError as e:
            pesan = str(e)
        return self._kirim(200, json.dumps({"pesan": pesan}))

def main():
    if not PASSWORD or "ISI_PASSWORD" in PASSWORD:
        print("DASHBOARD_PASSWORD belum diisi di .env — dashboard MATI."); raise SystemExit(1)
    print(f"Panel Steel jalan di http://{BIND}:{PORT}")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
