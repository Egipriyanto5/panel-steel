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
:root{--bg:#0d1117;--panel:#151b25;--panel2:#11161f;--line:#273142;--txt:#edf2f7;--mut:#9aa8ba;--grn:#34d399;--grn2:#2ee6a8;--amber:#fbbf24;--red:#fb7185;--blue:#60a5fa}
*{box-sizing:border-box}body{font-family:system-ui,-apple-system,sans-serif;background:radial-gradient(900px 420px at 85% -120px,rgba(52,211,153,.10),transparent 60%),var(--bg);color:var(--txt);margin:0;padding:16px 14px 120px;max-width:1100px;margin-inline:auto}
button{background:#1c2534;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:9px 13px;cursor:pointer;font-weight:600;font-size:13px}
button:active{transform:scale(.98)}button.primary{background:var(--grn);color:#06281c;border:0;font-weight:800}
button.stop{background:#3a1620;color:#fecdd3;border-color:rgba(251,113,133,.4)}
button.jalan{background:var(--grn);color:#06281c;border:0;font-weight:800}
input,textarea,select{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;width:100%;margin:4px 0 10px;font-size:14px}
.head{display:flex;align-items:flex-start;gap:12px}
.logo{width:44px;height:44px;border-radius:13px;background:#0d2b21;border:1px solid rgba(52,211,153,.35);color:var(--grn);display:flex;align-items:center;justify-content:center;font-size:20px;font-weight:900}
.head h1{margin:0;font-size:21px}.head .sub{color:var(--mut);font-size:13px}.head .tgl{color:var(--mut);font-size:12px}
.pill{margin-left:auto;border:1px solid rgba(251,191,36,.45);color:var(--amber);background:rgba(251,191,36,.08);border-radius:99px;padding:6px 13px;font-size:13px;font-weight:700;white-space:nowrap}
.pill.on{border-color:rgba(52,211,153,.45);color:var(--grn);background:rgba(52,211,153,.08)}
.hero{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:20px;margin:16px 0 12px}
.hero .k{color:var(--mut);font-size:12px;letter-spacing:.12em}
.hero .saldo{font-size:44px;font-weight:900;letter-spacing:-1px;margin:2px 0}
.hero .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.hero .info{color:var(--mut);font-size:13px;margin-right:auto}
.banner{border-radius:14px;padding:14px 16px;margin:10px 0;display:flex;gap:10px;align-items:center}
.banner b{display:block}.banner span{color:var(--mut);font-size:13px}
.banner.fb{background:rgba(251,191,36,.07);border:1px solid rgba(251,191,36,.35)}
.banner.sp{background:rgba(251,113,133,.06);border:1px solid rgba(251,113,133,.3)}
.banner button{margin-left:auto;white-space:nowrap}
.stats{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:12px 0}
.stat{background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:13px;text-align:left}
.stat .k{color:var(--mut);font-size:13px}.stat b{font-size:26px;display:block;margin:2px 0}
.stat .d{color:var(--mut);font-size:12px}.dotc{display:inline-block;width:8px;height:8px;border-radius:99px;margin-right:6px}
#msg{color:var(--grn2);font-size:13px;margin:8px 2px;min-height:16px}
.tabs{display:flex;gap:6px;background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:6px;margin:10px 0;overflow-x:auto}
.tabs button{flex:1;border:0;background:transparent;color:var(--mut);white-space:nowrap;padding:10px 8px}
.tabs button.on{background:#232e42;color:var(--txt)}
.count{background:#2b3850;border-radius:99px;padding:1px 8px;font-size:12px;margin-left:4px}
.sec{display:flex;align-items:center;gap:10px;margin:18px 0 4px}.sec h2{margin:0;font-size:19px}
.sec .sub{color:var(--mut);font-size:13px}.sec button{margin-left:auto}
.tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0}
.tools input{width:220px;margin:0}.tools select{width:auto;margin:0}
.chip{border-radius:99px;padding:8px 14px}.chip.on{background:var(--grn);color:#06281c;border:0;font-weight:800}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
@media(max-width:640px){.grid{grid-template-columns:repeat(2,1fr);gap:8px}.stats{grid-template-columns:repeat(3,1fr)}.hero .saldo{font-size:36px}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px;min-width:0}
.card .top{display:flex;gap:9px;align-items:center}
.ava{width:36px;height:36px;border-radius:99px;background:#232e42;display:flex;align-items:center;justify-content:center;font-weight:800;flex:none}
.card .nama{font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card .sal{margin-left:auto;text-align:right;font-weight:800}.card .sal small{display:block;color:var(--mut);font-weight:400}
.st{font-size:11px;border-radius:99px;padding:2px 9px;border:1px solid var(--line);color:var(--mut);white-space:nowrap}
.st.ok{color:var(--grn);border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.08)}
.st.warn{color:var(--amber);border-color:rgba(251,191,36,.4)}
.st.bad{color:#fecdd3;border-color:rgba(251,113,133,.4);background:rgba(251,113,133,.08)}
.card .status{color:var(--mut);font-size:13px;margin:8px 0}
.prog{display:flex;justify-content:space-between;font-size:13px;margin-top:8px}
.bar{height:7px;background:var(--panel2);border-radius:99px;overflow:hidden;margin:6px 0 10px}
.bar i{display:block;height:100%;background:var(--grn)}
.boxes{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.box{background:var(--panel2);border:1px solid var(--line);border-radius:11px;padding:9px}
.box .k{color:var(--mut);font-size:11px}.box b{font-size:14px}
.ip{color:var(--mut);font-size:12px;margin:10px 0 4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}.acts button{padding:7px 10px;font-size:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:16px;margin:12px 0}
label{font-size:13px;color:var(--mut)}.kecil{font-size:12px;color:var(--mut)}.warn{color:var(--amber);font-size:13px}
.controls{position:fixed;left:0;right:0;bottom:0;background:rgba(13,17,23,.96);border-top:1px solid var(--line);z-index:9}
.controls-inner{max-width:1100px;margin:auto;display:flex;gap:8px;align-items:center;padding:10px 14px;flex-wrap:wrap}
.controls .state{color:var(--mut);font-size:13px;margin-right:auto}
.controls button{padding:12px 16px}
#imp_status{font-size:13px;margin:8px 0;min-height:18px;color:var(--grn2);word-break:break-all}
#imp_status.err{color:#fecdd3}
#imp_bar_wrap{display:none;background:var(--panel2);border:1px solid var(--line);border-radius:99px;height:12px;overflow:hidden;margin:6px 0 10px}
#imp_bar{height:100%;width:0;background:var(--grn);transition:width .2s}
button:disabled{opacity:.5}
</style></head><body>
<div class="head"><div class="logo">▦</div><div>
<h1>Panel Steel</h1><div class="sub">Kelola &amp; pantau semua akun</div>
<div class="tgl" id="tgl"></div></div>
<span class="pill" id="sistem">Memuat…</span>
<button onclick="logout()">Logout</button></div>
<div id="atas"></div><div id="msg"></div>
<nav class="tabs" id="tabs"></nav><div id="isi">Memuat...</div>
<div class="controls"><div class="controls-inner">
<span class="state" id="bawah"></span>
<button class="jalan" onclick="aksi('start_all')">▶ JALANKAN SEMUA</button>
<button onclick="aksi('start_ulang')">↻ JALANKAN ULANG</button>
<button onclick="aksi('cek')">CEK</button>
<button class="stop" onclick="aksi('stop_all')">■ STOP SEMUA</button>
</div></div>
<script>
let csrf="",data=null,tab="akun",cari="",filter="semua",urut="status",wdFilter="semua";
/* File import disimpan di variabel, BUKAN cuma di input: polling dashboard
   me-render ulang #isi tiap 5 detik dan pilihan file di input ikut hilang
   (bug: file dipilih tapi tidak pernah muncul/terbaca). */
let impFile=null,impStatus="",impErr=false,impBusy=false,impPct=-1;
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>\"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function api(path,body){const r=await fetch(path,{method:body?"POST":"GET",
 headers:{"Content-Type":"application/json","X-CSRF":csrf},body:body?JSON.stringify(body):undefined});
 const j=await r.json().catch(()=>({}));if(j.csrf)csrf=j.csrf;
 if(j.pesan)$("msg").textContent=j.pesan;return j;}
async function muat(){data=await api("/api/status");gambar();}
async function logout(){await api("/api/logout",{});location.reload();}
function sisa(ts){if(!ts)return"";let d=Math.max(0,ts-Date.now()/1000);
 return " ("+Math.floor(d/3600)+"j "+Math.floor(d%3600/60)+"m lagi)";}
function kelasSt(a){const s=String(a.status).toLowerCase();
 if(a.tab!=="akun"||["macet","sesi mati","error"].includes(s))return"bad";
 if(s.includes("jeda")||s.includes("cooldown")||s.includes("nunggu"))return"warn";
 return a.running?"ok":"";}
function kartu(a){
 const max=data.settings.max_hari||240,pct=Math.min(100,a.hari_ini/max*100);
 const sisaT=Math.max(0,max-a.hari_ini);
 return `<div class="card"><div class="top"><div class="ava">${esc(a.nama[0].toUpperCase())}</div>
 <div style="min-width:0"><div class="nama">${esc(a.nama)}</div>
 <span class="st ${kelasSt(a)}">● ${esc(a.status)}</span></div>
 <div class="sal">$${a.balance>=0?a.balance.toFixed(4):"-"}<small>saldo</small></div></div>
 <div class="status">Status ${esc(a.status)}${a.running?" · jalan":""}</div>
 <div class="prog"><span>Tugas 24 jam ${a.hari_ini}/${max}</span><span>${Math.round(pct)}%</span></div>
 <div class="bar"><i style="width:${pct}%"></i></div>
 <div class="boxes"><div class="box"><div class="k">Antrean Q</div><b>${a.queue} tugas</b></div>
 <div class="box"><div class="k">Sisa target</div><b>${sisaT} tugas</b></div>
 <div class="box"><div class="k">Disetujui / Review</div><b>A${a.approved>=0?a.approved:"-"} / R${a.review>=0?a.review:"-"}</b></div></div>
 <div class="ip">🌐 IP proxy: ${a.proxy_ip?esc(a.proxy_ip):(a.proxy_on?"belum dicek":"proxy mati")} · profile Steel ${a.profile_set?"tersimpan":"belum"}</div>
 ${a.info?`<div class="warn">! ${esc(a.info)}${sisa(a.feedback_until||a.suspend_recheck_at||a.rest_until)}</div>`:""}
 <div class="acts">${a.running?`<button class="stop" onclick="aksi('stop','${esc(a.nama)}')">STOP AKUN</button>`
  :`<button class="jalan" onclick="aksi('start','${esc(a.nama)}')">${a.tab==="akun"?"▶ JALANKAN":"COBA LAGI"}</button>`}
 <button onclick="aksi('ganti_ip','${esc(a.nama)}')">🌐 GANTI IP</button>
 <button onclick="aksi('reset','${esc(a.nama)}')">RESET PARKIR</button>
 <button onclick="if(confirm('Hapus ${esc(a.nama)}?'))aksi('hapus','${esc(a.nama)}')">HAPUS</button></div></div>`;}
function gambar(){
 const st=data.stats;
 $("tgl").textContent=new Date().toLocaleDateString("id-ID",{weekday:"long",day:"numeric",month:"long",year:"numeric"})
  +" · "+new Date().toLocaleTimeString("id-ID");
 const sis=$("sistem");sis.textContent=st.running?"Sistem berjalan":"Sistem berhenti";
 sis.className="pill"+(st.running?" on":"");
 $("atas").innerHTML=`<div class="hero"><div class="k">TOTAL SALDO</div>
 <div class="saldo">$${st.saldo.toFixed(4)}</div><div class="row">
 <span class="info">${st.total} akun · follow + like · auto WD &gt; $0.10 · ${st.feedback} Feedback · ${st.suspend} Suspend</span>
 <button onclick="tab='wd';gambar()">Lihat penarikan</button>
 <button class="primary" onclick="tab='setting';gambar()">+ Tambah akun</button></div></div>`
 +(st.feedback?`<div class="banner fb"><div><b>${st.feedback} akun sedang dibatasi (Feedback)</b>
   <span>Istirahat sampai cooldown selesai, recheck otomatis 1x. Akun lain tetap jalan.</span></div>
   <button onclick="tab='feedback';gambar()">Tinjau Feedback</button></div>`:"")
 +(st.suspend?`<div class="banner sp"><div><b>${st.suspend} akun suspend / checkpoint</b>
   <span>Istirahat total, recheck otomatis tiap 1 jam. Perbaiki manual di Ig Hub / COBA LAGI sesudahnya.</span></div>
   <button onclick="tab='suspend';gambar()">Tinjau Suspend</button></div>`:"")
 +`<div class="stats">
  <button class="stat" onclick="filter='semua';tab='akun';gambar()"><span class="k"><span class="dotc" style="background:#34d399"></span>Aktif</span><b>${st.aktif}</b><span class="d">Sedang berjalan / antri</span></button>
  <button class="stat" onclick="filter='jeda';tab='akun';gambar()"><span class="k"><span class="dotc" style="background:#fbbf24"></span>Jeda</span><b>${st.jeda}</b><span class="d">Istirahat antar tugas</span></button>
  <button class="stat" onclick="filter='stop';tab='akun';gambar()"><span class="k"><span class="dotc" style="background:#fb7185"></span>STOP</span><b>${st.stop}</b><span class="d">Berhenti / sesi mati</span></button>
  <button class="stat" onclick="filter='macet';tab='akun';gambar()"><span class="k"><span class="dotc" style="background:#60a5fa"></span>Macet</span><b>${st.macet}</b><span class="d">Perlu dijalankan ulang</span></button>
  <button class="stat" onclick="filter='siap_wd';tab='akun';gambar()"><span class="k"><span class="dotc" style="background:#2ee6a8"></span>Siap WD</span><b>${st.siap_wd}</b><span class="d">Saldo lewat $0.10</span></button></div>`;
 $("bawah").textContent=`${st.aktif} akun aktif · ${st.feedback} Feedback · ${st.suspend} Suspend · ${st.siap_wd} siap WD`;
 const tabs=[["akun","Akun"],["feedback","Feedback"],["suspend","Suspend"],["wd","Log WD"],["riwayat","Riwayat"],["setting","Setting"]];
 $("tabs").innerHTML=tabs.map(([k,n])=>{const c=(k==="feedback"&&st.feedback)?`<span class="count">${st.feedback}</span>`
   :(k==="suspend"&&st.suspend)?`<span class="count">${st.suspend}</span>`:"";
  return `<button class="${tab===k?"on":""}" onclick="tab='${k}';gambar()">${n}${c}</button>`;}).join("");
 let h="";
 if(["akun","feedback","suspend"].includes(tab)){
  const judul=tab==="akun"?"Akun":tab==="feedback"?"Feedback":"Suspend";
  const list0=data.accounts.filter(a=>a.tab===tab);
  h=`<div class="sec"><div><h2>${judul}</h2><div class="sub">${tab==="akun"
    ?`Menampilkan ${list0.length} dari ${list0.length} akun. Feedback/Suspend di tab sendiri.`
    :tab==="feedback"?"Berhenti total sampai cooldown habis, lalu recheck 1x."
    :"Berhenti total, recheck otomatis tiap 1 jam."}</div></div>
    <button class="primary" onclick="tab='setting';gambar()">+ Tambah akun</button></div>`;
  if(tab==="akun")h+=`<div class="tools"><input placeholder="Cari akun..." value="${esc(cari)}" oninput="cari=this.value;gambarAkun()">
   ${[["semua","Semua"],["jeda","● Jeda"],["stop","● STOP"],["macet","● Macet"],["siap_wd","● Siap WD"],["sesi","Sesi Mati"]]
     .map(([k,n])=>`<button class="chip ${filter===k?"on":""}" onclick="filter='${k}';gambar()">${n}</button>`).join("")}
   <select onchange="urut=this.value;gambarAkun()">
    <option value="status" ${urut==="status"?"selected":""}>Urutkan: Status</option>
    <option value="nama" ${urut==="nama"?"selected":""}>Urutkan: Nama</option>
    <option value="saldo" ${urut==="saldo"?"selected":""}>Urutkan: Saldo</option></select></div>
   <div id="daftar"></div>`;
  else h+=`<div class="grid">${list0.map(kartu).join("")||"<p>Tidak ada akun.</p>"}</div>`;
 }else if(tab==="wd"){
  const list=data.wd_log.filter(w=>wdFilter==="semua"||w.status===wdFilter);
  h=`<div class="panel"><h2>Log Withdraw</h2><p class="kecil">Auto WD saldo &gt; $0.10, wallet tersamar.</p>
  ${["semua","submitted","repeated","error","unknown"].map(f=>`<button onclick="wdFilter='${f}';gambar()">${f}</button>`).join(" ")}
  <button onclick="exportWd()">EXPORT LOG WD</button></div>`
  +(list.map(w=>`<div class="panel">${new Date(w.time*1000).toLocaleString("id-ID")} · <b>${esc(w.account)}</b> · ${esc(w.status)} · $${w.amount} ${esc(w.wallet_masked)}<br><span class="kecil">${esc(w.message)}</span></div>`).join("")||"<p>Belum ada WD.</p>");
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
  <div class="panel"><h2>Backup / Pindah Akun</h2>
  <p class="warn">File export = akses login semua akun, jangan kirim ke siapa pun. API key Steel &amp; password proxy tidak ikut.</p>
  <button onclick="exportAkun()">EXPORT SEMUA AKUN</button>
  <label>Import file backup / EXPORT AKUN AKTIF dari Panel Tugas</label>
  <input id="imp_file" type="file" onchange="pilihFile(this)">
  <div id="imp_status" class="${impErr?"err":""}">${esc(impStatus)||"Belum ada file dipilih."}</div>
  <div id="imp_bar_wrap" style="display:${impPct>=0?"block":"none"}"><div id="imp_bar" style="width:${Math.max(0,impPct)}%"></div></div>
  <button class="primary" id="imp_btn" ${impBusy?"disabled":""} onclick="importAkun()">${impBusy?"MENGIMPORT…":"IMPORT FILE ITU"}</button></div>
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
function gambarAkun(){
 let list=data.accounts.filter(a=>a.tab==="akun"&&a.nama.toLowerCase().includes(cari.toLowerCase()));
 if(filter==="jeda")list=list.filter(a=>String(a.status).toLowerCase().includes("jeda"));
 if(filter==="stop")list=list.filter(a=>!a.running);
 if(filter==="macet")list=list.filter(a=>a.status==="macet");
 if(filter==="siap_wd")list=list.filter(a=>a.siap_wd);
 if(filter==="sesi")list=list.filter(a=>a.state==="SESI MATI");
 if(urut==="nama")list.sort((x,y)=>x.nama.localeCompare(y.nama));
 if(urut==="saldo")list.sort((x,y)=>(y.balance||0)-(x.balance||0));
 if(urut==="status")list.sort((x,y)=>(y.running-x.running)||x.nama.localeCompare(y.nama));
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
function ukuran(n){return n>=1048576?(n/1048576).toFixed(2)+" MB":Math.max(1,Math.round(n/1024))+" KB";}
function setImpStatus(teks,err){impStatus=teks;impErr=!!err;
 const el=$("imp_status");if(el){el.textContent=teks;el.className=err?"err":"";}}
function setImpPct(p){impPct=p;const w=$("imp_bar_wrap"),b=$("imp_bar");
 if(w)w.style.display=p>=0?"block":"none";if(b)b.style.width=Math.max(0,p)+"%";}
async function pilihFile(input){const f=input.files&&input.files[0];
 if(!f){setImpStatus("Belum ada file dipilih.",true);return;}
 impFile=f;setImpPct(-1);
 setImpStatus("File kepilih: "+f.name+" ("+ukuran(f.size)+"), lagi dicek…");
 try{const j=JSON.parse(await f.text());
  if(!j||!Array.isArray(j.accounts))throw new Error("tidak ada daftar accounts");
  setImpStatus("✅ File siap: "+f.name+" ("+ukuran(f.size)+"), "+j.accounts.length+
   " akun. Tap IMPORT FILE ITU.");
 }catch(e){impFile=null;
  setImpStatus("❌ File "+f.name+" tidak bisa diimport: bukan JSON export Panel Tugas/Steel ("+e.message+"). Pilih file lain.",true);}}
function importAkun(){const f=impFile||($("imp_file")&&$("imp_file").files[0]);
 if(!f){setImpStatus("❌ Pilih file dulu, baru tap IMPORT.",true);return alert("Pilih file dulu");}
 if(impBusy)return;
 const pw=prompt("Password dashboard buat import:");if(!pw){setImpStatus("Import dibatalkan, file "+f.name+" tetap kepilih.");return;}
 impBusy=true;const btn=$("imp_btn");if(btn){btn.disabled=true;btn.textContent="MENGIMPORT…";}
 setImpPct(0);setImpStatus("Mengirim "+f.name+" ("+ukuran(f.size)+")… 0%");
 const fd=new FormData();fd.append("file",f,f.name);fd.append("reauth_password",pw);
 const xhr=new XMLHttpRequest();xhr.open("POST","/api/import");xhr.timeout=120000;
 xhr.setRequestHeader("X-CSRF",csrf);
 xhr.upload.onprogress=e=>{if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);
  setImpPct(p);setImpStatus("Mengirim "+f.name+"… "+p+"%"+(p>=100?" (server lagi proses)":""));}};
 const selesai=(teks,err)=>{impBusy=false;setImpPct(err?-1:100);setImpStatus(teks,err);
  const b=$("imp_btn");if(b){b.disabled=false;b.textContent="IMPORT FILE ITU";}};
 xhr.onload=()=>{let j={};try{j=JSON.parse(xhr.responseText);}catch(e){}
  if(xhr.status>=200&&xhr.status<300){impFile=null;const inp=$("imp_file");if(inp)inp.value="";
   selesai("✅ "+(j.pesan||"Import OK."));$("msg").textContent=j.pesan||"Import OK.";muat();}
  else selesai("❌ Import gagal ("+xhr.status+"): "+(j.pesan||"server tidak menjawab jelas")+
   " File tetap kepilih, perbaiki lalu tap IMPORT lagi.",true);};
 xhr.onerror=()=>selesai("❌ Import gagal: koneksi ke panel putus. File tetap kepilih, coba lagi.",true);
 xhr.ontimeout=()=>selesai("❌ Import timeout 2 menit. Cek tab Akun dulu sebelum import ulang (mungkin sudah masuk).",true);
 xhr.send(fd);}
/* Polling JANGAN render ulang tab Setting: form + pilihan file ke-reset.
   Tab lain tetap update tiap 5 detik seperti biasa. */
muat();setInterval(()=>{if(tab==="setting"||impBusy)return;
 if(!document.querySelector("textarea:focus,input:focus,select:focus"))muat();},5000);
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
        try: panjang = int(self.headers.get("Content-Length") or 0)
        except ValueError: panjang = 0
        if panjang > 32*1024*1024:
            return self._kirim(413, json.dumps({"pesan":"file terlalu besar (maks 32 MB)"}))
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
        ctype = self.headers.get("Content-Type") or ""
        if ctype.startswith("multipart/form-data"):
            try:
                fields = eng.parse_multipart_form(raw, ctype)
                nama_file, isi = fields.get("file") or (None, b"")
                body = {"reauth_password": (fields.get("reauth_password") or (None, b""))[1]
                        .decode("utf-8", "ignore"),
                        "filename": nama_file or "",
                        "text": isi.decode("utf-8")}
            except UnicodeDecodeError:
                return self._kirim(400, json.dumps(
                    {"pesan": "file bukan teks JSON (encoding tidak valid)"}))
            except ValueError as e:
                return self._kirim(400, json.dumps({"pesan": str(e)}))
        else:
            try: body = json.loads(raw or b"{}")
            except Exception: return self._kirim(400, json.dumps({"pesan":"JSON tidak valid"}))
        reauth = bool(PASSWORD) and hmac.compare_digest(
            str(body.get("reauth_password") or ""), PASSWORD)
        try:
            if path == "/api/logout":
                with LOCK: SESSIONS.pop(token, None)
                pesan = "Logout."
            elif path == "/api/tambah":
                a = ENGINE.add_account(body.get("nama"), body.get("cookie"), body.get("sessionid"))
                pesan = f"[{a['nama']}] tersimpan ({eng.account_state(a)})."
            elif path == "/api/aksi":
                cmd, nama = body.get("cmd"), body.get("nama") or ""
                pesan = {"start":lambda:ENGINE.start(nama),"stop":lambda:ENGINE.stop(nama),
                         "start_all":ENGINE.start_all,"start_ulang":ENGINE.start_ulang,
                         "stop_all":ENGINE.stop_all,"hapus":lambda:ENGINE.delete_account(nama),
                         "reset":lambda:ENGINE.reset_parkir(nama),
                         "ganti_ip":lambda:ENGINE.ganti_ip(nama),"cek":ENGINE.cek,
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
                if not reauth:
                    return self._kirim(403, json.dumps(
                        {"pesan": "password dashboard salah"}))
                if not str(body.get("text") or "").strip():
                    return self._kirim(400, json.dumps(
                        {"pesan": "file kosong / tidak terbaca, pilih file export lagi"}))
                try:
                    baru, ganti = ENGINE.import_data(body.get("text") or "")
                except ValueError as e:
                    return self._kirim(400, json.dumps({"pesan": str(e)}))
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
