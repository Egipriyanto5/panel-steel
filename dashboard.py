#!/usr/bin/env python3
"""Dashboard Panel Steel BARU — stdlib saja, gaya panel lama.

Login: DASHBOARD_PASSWORD di .env (wajib), password cuma login awal.
Bind dari .env, default 0.0.0.0:18082 publik (keputusan Egi,
akses http://IP-VPS:18082). Password wajib; jangan sebar IP+password.
Secret (API key Steel, password proxy, sessionid, cookie) tidak
pernah dikirim ke browser; export/import tanpa password ulang dan
tidak membawa API key/password proxy.
"""
import hmac
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import engine as eng

ENGINE = eng.Engine()
SESSIONS = {}
LOCK = threading.Lock()
GAGAL_LOGIN = {}  # ip -> [waktu gagal]
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
PORT = int(os.environ.get("DASHBOARD_PORT", "18082"))
BIND = os.environ.get("DASHBOARD_BIND", "0.0.0.0")

HTML = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel Steel</title><style>
:root{--bg:#0d1117;--panel:#151b25;--panel2:#11161f;--line:#273142;--txt:#edf2f7;--mut:#9aa8ba;--grn:#34d399;--amber:#fbbf24;--red:#fb7185}
*{box-sizing:border-box}body{font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--txt);margin:0 auto;padding:16px 14px 110px;max-width:1100px}
button{background:#1c2534;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:9px 13px;cursor:pointer;font-weight:600;font-size:13px}
button.primary,button.jalan{background:var(--grn);color:#06281c;border:0;font-weight:800}
button.stop{background:#3a1620;color:#fecdd3;border-color:rgba(251,113,133,.4)}
input,textarea,select{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;width:100%;margin:4px 0 10px;font-size:14px}
.head{display:flex;align-items:center;gap:12px}.head h1{margin:0;font-size:21px}
.sub,.kecil{color:var(--mut);font-size:13px}.pill{margin-left:auto;border:1px solid var(--line);border-radius:99px;padding:6px 13px;font-size:13px;font-weight:700}
.pill.on{color:var(--grn);border-color:rgba(52,211,153,.45)}
.hero{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:20px;margin:16px 0 12px}
.hero .k{color:var(--mut);font-size:12px;letter-spacing:.12em}.hero .saldo{font-size:42px;font-weight:900}
.stats{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin:12px 0}
.stat{background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:13px}
.stat .k{color:var(--mut);font-size:13px}.stat b{font-size:26px;display:block}
.tabs{display:flex;gap:6px;background:var(--panel2);border:1px solid var(--line);border-radius:14px;padding:6px;margin:10px 0;overflow-x:auto}
.tabs button{flex:1;border:0;background:transparent;color:var(--mut);white-space:nowrap}
.tabs button.on{background:#232e42;color:var(--txt)}
.count{background:#2b3850;border-radius:99px;padding:1px 8px;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
@media(max-width:640px){.grid{grid-template-columns:1fr}.stats{grid-template-columns:repeat(3,1fr)}}
.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px;margin:0 0 12px}
.nama{font-weight:700}.sal{float:right;font-weight:800;text-align:right}
.st{font-size:11px;border-radius:99px;padding:2px 9px;border:1px solid var(--line);color:var(--mut)}
.st.ok{color:var(--grn)}.st.warn{color:var(--amber)}.st.bad{color:#fecdd3}
.status{color:var(--mut);font-size:13px;margin:8px 0}.warn{color:var(--amber);font-size:13px}
.bar{height:7px;background:var(--panel2);border-radius:99px;overflow:hidden;margin:6px 0 10px}
.bar i{display:block;height:100%;background:var(--grn)}
.boxes{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.box{background:var(--panel2);border:1px solid var(--line);border-radius:11px;padding:9px}
.box .k{color:var(--mut);font-size:11px}
.acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.acts button{padding:7px 10px;font-size:12px}
.chip{border-radius:99px}.chip.on{background:var(--grn);color:#06281c;border:0;font-weight:800}
.tools{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}.tools input{width:220px;margin:0}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:8px;border-bottom:1px solid var(--line);text-align:left}
#msg{color:var(--grn);font-size:13px;min-height:16px;margin:8px 2px}
.controls{position:fixed;left:0;right:0;bottom:0;background:rgba(13,17,23,.97);border-top:1px solid var(--line)}
.controls-inner{max-width:1100px;margin:auto;display:flex;gap:8px;align-items:center;padding:10px 14px;flex-wrap:wrap}
.controls .state{color:var(--mut);font-size:13px;margin-right:auto}
label{font-size:13px;color:var(--mut)}
</style></head><body>
<div class="head"><div><h1>Panel Steel</h1>
<div class="sub">Kelola &amp; pantau semua akun · versi baru minimal</div></div>
<span class="pill" id="sistem">Memuat…</span>
<button onclick="logout()">Logout</button></div>
<div id="atas"></div><div id="msg"></div>
<nav class="tabs" id="tabs"></nav><div id="isi">Memuat...</div>
<div class="controls"><div class="controls-inner">
<span class="state" id="bawah"></span>
<button class="jalan" onclick="aksi('start_all')">▶ JALANKAN SEMUA</button>
<button onclick="aksi('start_ulang')">↻ JALANKAN ULANG</button>
<button onclick="aksi('cek')">CEK</button>
<button class="stop" onclick="stopSemua()">■ STOP SEMUA</button>
</div></div>
<script>
let csrf="",data=null,tab="akun",cari="",riwayatFilter="semua",riwayatAkun="",importFile=null,importStatus="",importBusy=false,importPass="";
let dirtyInputs={};
function catatDirty(e){const el=e.target;if(!el||!el.id||el.type==="file")return;
 dirtyInputs[el.id]={value:el.value,checked:!!el.checked};}
document.addEventListener("input",catatDirty);
document.addEventListener("change",catatDirty);
function hapusDirty(prefix){Object.keys(dirtyInputs).forEach(k=>{
 if(k.startsWith(prefix))delete dirtyInputs[k];});}
function pulihkanDirty(fokus){Object.entries(dirtyInputs).forEach(([id,v])=>{
  const el=$(id);if(!el||el.type==="file")return;
  if(el.type==="checkbox")el.checked=v.checked;else el.value=v.value;});
 if(fokus&&fokus.id){const el=$(fokus.id);if(el){el.focus();
  try{el.setSelectionRange(fokus.awal,fokus.akhir);}catch(e){}}}}
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function api(path,body){const r=await fetch(path,{method:body?"POST":"GET",
 headers:{"Content-Type":"application/json","X-CSRF":csrf},
 body:body?JSON.stringify(body):undefined});
 const j=await r.json().catch(()=>({}));j._status=r.status;if(j.csrf)csrf=j.csrf;
 if(j.pesan)$("msg").textContent=j.pesan;return j;}
async function muat(paksa){data=await api("/api/status");gambar(!!paksa);}
async function logout(){await api("/api/logout",{});location.reload();}
async function aksi(a,nama){const j=await api("/api/aksi",{aksi:a,nama:nama||""});
 if(j._status>=200&&j._status<300){if(a==="reset_setting")hapusDirty("s_");
  if(a==="hapus_semua")hapusDirty("f_");}muat(true);}
function stopSemua(){if(confirm("Stop semua akun yang jalan?"))aksi("stop_all");}
function sisa(ts){if(!ts)return"";let d=Math.max(0,ts-Date.now()/1000);
 return " ("+Math.floor(d/3600)+"j "+Math.floor(d%3600/60)+"m lagi)";}
function sisaDetik(ts){if(!ts)return"";let d=Math.ceil(ts-Date.now()/1000);
 if(d<=0)return" (bangun, lanjut...)";
 return " ("+(d>=60?Math.floor(d/60)+"m "+(d%60)+"dtk":d+"dtk")+" lagi)";}
function kelasSt(a){const s=String(a.status).toLowerCase();
 if(a.tab!=="akun"||s==="macet"||s==="logout"||s==="sesi mati")return"bad";
 if(s.includes("jeda")||s.includes("nunggu")||s.includes("cooldown"))return"warn";
 return a.running?"ok":"";}
function kartu(a){
 const max=data.settings.max_hari||240,pct=Math.min(100,a.hari_ini/max*100);
 return `<div class="card"><span class="sal">$${a.balance>=0?a.balance.toFixed(4):"-"}<div class="kecil">saldo</div></span>
 <div class="nama">${esc(a.nama)}</div>
 <span class="st ${kelasSt(a)}">● ${esc(a.status)}${a.running?" · jalan":""}</span>
 <div class="status">Target ${esc(a.target)} · jam ini ${a.jam_ini}/${data.settings.max_jam}</div>
 <div>Tugas 24 jam ${a.hari_ini}/${max} (${Math.round(pct)}%)</div>
 <div class="bar"><i style="width:${pct}%"></i></div>
 <div class="boxes"><div class="box"><div class="k">Antrean Q</div><b>${a.queue}</b></div>
 <div class="box"><div class="k">Sisa target</div><b>${Math.max(0,max-a.hari_ini)}</b></div>
 <div class="box"><div class="k">Disetujui</div><b>${a.approved>=0?a.approved:"-"}</b></div>
 <div class="box"><div class="k">Penghasilan hari ini</div><b>$${(a.earn_today||0).toFixed(4)}</b></div>
 <div class="box"><div class="k">Follow / Like hari ini</div><b>${a.follow_hari_ini||0} / ${a.like_hari_ini||0}</b></div>
 <div class="box"><div class="k">Kuota</div><b>${a.kuota===null||a.kuota===undefined?"mati":a.kuota}</b></div></div>
 ${a.rest_sisa_detik?`<div class="warn">Istirahat sisa ${Math.floor(a.rest_sisa_detik/3600)}j ${Math.floor(a.rest_sisa_detik%3600/60)}m</div>`:""}
 <div class="kecil" style="margin-top:8px">Profile Steel ${a.profile_set?"tersimpan":"belum"} · cookie IG ${a.ig_full_cookie?("full "+a.ig_cookie_count):"sessionid saja"} · proxy ${a.proxy_gagal?'<b style="color:var(--red)">PROXY GAGAL</b>':a.proxy_cek_ok?("OK"+(a.proxy_ip?" exit "+esc(a.proxy_ip):"")):a.proxy_on?"nyala (rotate, belum dicek)":"MATI (tanpa proxy)"}${a.proxy_cek_time?" · cek "+new Date(a.proxy_cek_time*1000).toLocaleString("id-ID"):""}${a.proxy_cek_error?" · "+esc(a.proxy_cek_error):""} · sesi Steel ${a.steel_sessions}${a.session_idle?` · session idle dipakai ulang (umur ${Math.floor(a.session_idle.umur_detik/60)}m, sisa ${Math.ceil(a.session_idle.sisa_detik/60)}m)`:""} · credits ${a.steel_credits}${a.steel_last_session_id?` · <a href="https://app.steel.dev/sessions/${encodeURIComponent(a.steel_last_session_id)}" target="_blank" rel="noopener">🎬 Bukti session terakhir</a>`:""}</div>
 ${a.info?`<div class="warn">! ${esc(a.info)}${a.wake_at&&a.wake_at>Date.now()/1000?`<span data-wake="${a.wake_at}">${sisaDetik(a.wake_at)}</span>`:sisa(a.feedback_until||a.rest_until)}</div>`:""}
 ${a.pending_uncertain?`<div class="warn">! Klik-uncertain lama: tugas diblokir, akun lanjut tugas lain.</div>`:""}
 <div class="acts">${a.running
  ?`<button class="stop" onclick="aksi('stop','${esc(a.nama)}')">STOP</button>`
  :(a.tab==="akun"
    ?`<button class="jalan" onclick="aksi('start','${esc(a.nama)}')">▶ JALANKAN</button>`
    :a.tab==="logout"
    ?`<button class="jalan" onclick="perbaikiSessionid('${esc(a.nama)}')">PERBAIKI SESSIONID</button>
      <button onclick="aksi('recheck','${esc(a.nama)}')">COBA LAGI (recheck manual)</button>`
    :`<button class="jalan" onclick="aksi('recheck','${esc(a.nama)}')">COBA LAGI (recheck manual)</button>`)}
 <button onclick="aksi('cek_ig','${esc(a.nama)}')">CEK IG</button>
 <button onclick="aksi('refresh_wallet','${esc(a.nama)}')">PERBARUI SALDO</button>
 <button onclick="if(confirm('Tarik saldo ${esc(a.nama)} sekarang?'))aksi('wd_manual','${esc(a.nama)}')">TARIK SALDO</button>
 <button onclick="aksi('cek_proxy','${esc(a.nama)}')">CEK PROXY</button>
 <button onclick="aksi('ganti_ip','${esc(a.nama)}')">GANTI IP</button>
 <button onclick="aksi('reset','${esc(a.nama)}')">RESET PARKIR</button>
 <button onclick="if(confirm('Hapus ${esc(a.nama)}?'))aksi('hapus','${esc(a.nama)}')">HAPUS</button>
 </div></div>`;}
function formAkun(){return `<div class="panel"><h3>Tambah / Perbaiki Akun</h3>
 <label>Username IG</label><input id="f_nama" placeholder="username">
 <label>Cookie pr.social (export cookie-editor JSON, harus ada token + kd)</label>
 <input id="f_cookie" type="password" autocomplete="off" placeholder='tempel cookie JSON token + kd (tersembunyi)'>
 <label>&lt;&lt;&lt; TEMPEL FULL COOKIE IG JSON DI SINI (disarankan, lebih awet) &gt;&gt;&gt;</label>
 <input id="f_ig_cookie" type="password" autocomplete="off" placeholder="export cookie-editor JSON dari instagram.com, semua cookie (tersembunyi •••)">
 <label>atau sessionid IG saja</label>
 <input id="f_sess" type="password" autocomplete="off" placeholder="tempel sessionid (tersembunyi •••)">
 <label>Nama/ID profil browser Steel (opsional, kosong = dibuat otomatis)</label>
 <input id="f_profile" placeholder="profileId Steel">
 <label>User-Agent akun ini (opsional)</label><input id="f_ua">
 <button class="primary" onclick="simpanAkun()">SIMPAN AKUN</button>
 <div class="acts"><button class="stop" onclick="if(confirm('Hapus SEMUA akun dari panel?'))aksi('hapus_semua')">KOSONGKAN SEMUA AKUN</button></div>
 <div class="kecil">Full cookie IG di-inject SEKALI ke profile Steel tetap per akun; sesi berikutnya profile itu dipakai, sessionid tidak di-reinject tiap sesi. Perbaiki akun: isi username sama + full cookie/sessionid baru, parkir bersih otomatis. Kosongkan kotak yang tidak diganti. Semua cookie dimasker, tidak tampil di layar/log.</div></div>`;}
async function simpanAkun(){const j=await api("/api/tambah",{nama:$("f_nama").value,
 cookie:$("f_cookie").value,sessionid:$("f_sess").value,ig_cookie:$("f_ig_cookie").value,
 steel_profile_id:$("f_profile").value,ua:$("f_ua").value});
 if(j._status>=200&&j._status<300)hapusDirty("f_");muat(true);}
function perbaikiSessionid(nama){const n=$("f_nama"),s=$("f_ig_cookie")||$("f_sess");
 if(n)n.value=nama;if(s){s.value="";s.focus();
  s.scrollIntoView({behavior:"smooth",block:"center"});}
 $("msg").textContent="Tempel FULL COOKIE IG JSON baru untuk "+nama+" lalu SIMPAN AKUN.";}
function daftarAkun(tabNama){
 let list=data.accounts.filter(a=>a.tab===tabNama);
 if(cari)list=list.filter(a=>a.nama.toLowerCase().includes(cari.toLowerCase()));
 let h=`<div class="tools"><input id="cari_akun" placeholder="Cari akun…" value="${esc(cari)}"
  oninput="cari=this.value" onchange="gambar(true)"></div>`;
 if(tabNama==="logout"){h+=`<div class="panel"><h3>STOP/LOGOUT — halaman login IG</h3>
  <div class="kecil">Akun di sini berhenti total (tidak ikut Jalankan Semua).
  Perbaiki: tekan PERBAIKI SESSIONID di kartu akun, tempel full cookie IG JSON baru di form
  di bawah, SIMPAN AKUN — akun balik ke tab Akun.</div></div>`+formAkun();}
 if(tabNama==="akun"){h+=formAkun();
  const catatan=data.events.slice(0,5);
  if(catatan.length)h+=`<div class="panel"><h3>Catatan terbaru</h3>${
   catatan.map(e=>`<div class="kecil">${new Date(e.time*1000).toLocaleString("id-ID")} · ${esc(e.kategori||"sistem")} · ${esc(e.text)}${e.count>1?` <b>×${e.count}</b>`:""}</div>`).join("")}</div>`;}
 h+=list.length?`<div class="grid">${list.map(kartu).join("")}</div>`
   :`<div class="panel">Tidak ada akun di tab ini.</div>`;
 return h;}
function tabWD(){
 if(!data.wd_log.length)return `<div class="panel">Belum ada catatan WD.</div>`;
 return `<div class="panel"><table><tr><th>Waktu</th><th>Akun</th><th>Jumlah</th><th>Status</th><th>Pesan</th></tr>
 ${data.wd_log.map(w=>`<tr><td>${new Date(w.time*1000).toLocaleString("id-ID")}</td>
 <td>${esc(w.account)}</td><td>$${Number(w.amount||0).toFixed(2)}</td>
 <td>${esc(w.status)}</td><td>${esc(w.message)} ${esc(w.wallet_masked||"")}</td></tr>`).join("")}
 </table></div>`;}
function tabDompet(){
 const total=data.accounts.reduce((x,a)=>x+(a.balance>0?a.balance:0),0);
 return `<div class="panel"><h3>Dompet</h3>
 <div class="hero" style="margin:0 0 12px"><div class="k">TOTAL SALDO SEMUA AKUN</div>
 <div class="saldo">$${total.toFixed(4)}</div>
 <div class="sub">Penghasilan hari ini $${(data.stats.earn_today||0).toFixed(4)}</div></div>
 <div class="acts"><button class="primary" onclick="aksi('refresh_wallet')">PERBARUI SEMUA SALDO</button></div>
 <table><tr><th>Akun</th><th>Saldo</th><th>Hari ini</th><th></th></tr>
 ${data.accounts.map(a=>`<tr><td>${esc(a.nama)}</td>
 <td>$${a.balance>=0?a.balance.toFixed(4):"-"}</td>
 <td>$${(a.earn_today||0).toFixed(4)}</td>
 <td><button onclick="aksi('refresh_wallet','${esc(a.nama)}')">Perbarui</button>
 <button onclick="if(confirm('Tarik saldo ${esc(a.nama)}?'))aksi('wd_manual','${esc(a.nama)}')">Tarik Saldo</button></td></tr>`).join("")}
 </table><h4>Riwayat pencairan</h4>${tabWD()}</div>`;}
function tabRiwayat(){
 const cats=[["semua","Semua"],["sukses","Sukses"],["error","Error"],
  ["feedback","Feedback"],["suspend","Suspend"],["logout","Logout"],
  ["wd","WD"],["sistem","Sistem"]];
 let list=data.events;
 if(riwayatFilter!=="semua")list=list.filter(e=>(e.kategori||"sistem")===riwayatFilter);
 if(riwayatAkun)list=list.filter(e=>(e.akun||"")===riwayatAkun);
 return `<div class="tools"><select id="riwayat_akun" style="width:220px;margin:0"
   onchange="riwayatAkun=this.value;gambar(true)">
   <option value="">Semua akun</option>
   ${data.accounts.map(a=>`<option value="${esc(a.nama)}" ${riwayatAkun===a.nama?"selected":""}>${esc(a.nama)}</option>`).join("")}
   </select>${cats.map(([k,label])=>{
   const n=k==="semua"?data.events.length
     :data.events.filter(e=>(e.kategori||"sistem")===k).length;
   return `<button class="chip ${riwayatFilter===k?"on":""}"
     onclick="riwayatFilter='${k}';gambar(true)">${label} <span class="count">${n}</span></button>`;}).join("")}</div>
 <div class="panel">${list.length?list.map(e=>
  `<div style="padding:7px 0;border-bottom:1px solid var(--line)">
   <span class="kecil">${new Date(e.time*1000).toLocaleString("id-ID")}</span>
   <span class="st">${esc(e.kategori||"sistem")}</span> ${esc(e.text)}</div>`).join("")
  :"Tidak ada riwayat kategori ini."}</div>`;}
function tabBiaya(){
 const st=data.stats,s=data.settings;
 return `<div class="panel"><h3>Biaya Steel (perkiraan)</h3>
 <div class="stats">
 <div class="stat"><div class="k">Total sesi Steel</div><b>${st.steel_sessions}</b></div>
 <div class="stat"><div class="k">Credits terpakai tercatat</div><b>${st.steel_credits}</b></div>
 <div class="stat"><div class="k">Saldo Wallet terakhir (manual)</div><b>${s.steel_wallet_last?"$"+s.steel_wallet_last:"-"}</b></div>
 <div class="stat"><div class="k">Sisa perkiraan</div><b>${st.steel_sisa_est===null?"-":"$"+st.steel_sisa_est}</b></div>
 </div>
 <p class="kecil">Jujur: saldo total Steel hanya ada di dashboard steel.dev
 (Plan &amp; balance → Wallet), API tidak bisa baca saldo total.
 Panel hanya mencatat <b>creditsUsed per sesi</b> kalau Steel
 mengirimnya saat release. Sisa di atas = saldo Wallet yang kamu
 isi manual di Setting dikurangi credits tercatat sesudahnya.
 Kalau creditsUsed tidak dikirim Steel, angka credits tetap 0 —
 cek Wallet untuk angka pasti, dan dari situ putuskan top-up /
 upgrade / ganti API key.</p>
 <table><tr><th>Akun</th><th>Sesi</th><th>Credits</th><th>Info terakhir</th></tr>
 ${data.accounts.map(a=>`<tr><td>${esc(a.nama)}</td><td>${a.steel_sessions}</td>
 <td>${a.steel_credits}</td><td>${esc(a.steel_last_info)}</td></tr>`).join("")}
 </table></div>`;}
function num(id,label,val,min,max,step){return `<label>${label}</label>
 <input id="${id}" type="number" min="${min}" max="${max}" step="${step||1}" value="${val}">`;}
function chk(id,label,val){return `<label><input id="${id}" type="checkbox"
 style="width:auto" ${val?"checked":""}> ${label}</label><br>`;}
function sel(id,label,val,opsi){return `<label>${label}</label><select id="${id}">
 ${opsi.map(([v,t])=>`<option value="${v}" ${val===v?"selected":""}>${t}</option>`).join("")}</select>`;}
function tabSetting(){
 const s=data.settings;
 return `<div class="panel"><h3>Setting</h3>
 <label>&lt;&lt;&lt; ISI API KEY STEEL DI SINI, 1 KEY PER BARIS &gt;&gt;&gt; (stok ${s.steel_api_key_count||0}, butuh minimal ${s.steel_api_key_needed||1}; kosongkan kalau tidak diganti)</label>
 <textarea id="s_key" rows="5" autocomplete="off" placeholder="key1&#10;key2&#10;key3&#10;key4&#10;key5"></textarea>
 <div class="kecil">Steel maks 10 browser bersamaan per API key — rotate otomatis: key penuh/kredit habis langsung pindah key berikutnya dan lanjut tugas yang sama, tidak skip. Paralel 50 = stok minimal 5 API key.</div>
 <h4>Mode &amp; tugas</h4>
 ${sel("s_mode","Mode akun",s.mode_akun,[["satu","Satu akun"],["bergantian","Bergantian saat kuota habis"],["bersamaan","Semua bersamaan (paralel maks 50)"]])}
 ${sel("s_jenis","Jenis tugas IG",s.jenis_tugas,[["semua","Semua (Follow + Like)"],["follow","Hanya Follow"],["like","Hanya Like"]])}
 ${num("s_paralel","Paralel akun (1-50, bawaan 50)",s.paralel,1,50)}
 ${num("s_stagger","Stagger antar akun saat Jalankan Semua (detik, bawaan 15 — jangan serentak)",s.stagger_detik,0,120)}
 ${num("s_pacing","Pacing global start pr.social (detik antar start, bawaan 1; 0=mati)",s.pacing_global_detik,0,30)}
 ${num("s_jam","Cap per jam (maks 10)",s.max_jam,1,10)}
 ${num("s_hari","Cap per 24 jam (maks 240)",s.max_hari,1,240)}
 ${num("s_jeda","Jeda antar aksi (menit, bawaan 2 — cap 10/jam selesai ~20 menit)",s.jeda_menit,0,1440)}
 ${num("s_jeda_aman","Jeda aman antar aksi (detik)",s.jeda_aman_detik,0,3600)}
 ${num("s_tahan","Tahan tugas sebelum aksi (detik)",s.tahan_tugas_detik,0,600)}
 ${num("s_cek_kosong","Jeda cek ulang saat tugas kosong (detik)",s.jeda_cek_kosong_detik,5,3600)}
 <h4>pr.social</h4>
 <label>Alamat situs pr.social</label><input id="s_pr_url" value="${esc(s.pr_base_url)}">
 ${num("s_pr_timeout","Batas tunggu login/request pr.social (ms)",s.pr_login_timeout_ms,5000,300000,1000)}
 <label>User-Agent pr.social (kosong = Chrome bawaan)</label>
 <input id="s_pr_ua" value="${esc(s.pr_ua)}" placeholder="kosong = bawaan">
 <h4>Instagram / Steel</h4>
 ${num("s_tunggu_follow","Tunggu tombol Follow (ms)",s.tunggu_follow_ms,1000,120000,1000)}
 ${num("s_tunggu_like","Tunggu tombol Like (ms)",s.tunggu_like_ms,1000,120000,1000)}
 ${num("s_retry","Retry per tugas sebelum klik (klik uncertain tidak diulang)",s.retry_tugas,0,5)}
 ${num("s_klik_timeout","Timeout klik tombol (ms, bawaan 15000)",s.klik_timeout_ms,3000,30000,1000)}
 ${chk("s_batal_macet","Batalkan tugas macet saat mulai",s.batalkan_macet_awal)}
 ${chk("s_screenshot","Simpan screenshot sebelum Follow",s.screenshot_sebelum_follow)}
 ${num("s_reuse","Session Steel dipakai ulang idle antar tugas maks (detik, bawaan 720=12 menit; 0=mati)",s.reuse_session_detik,0,720)}
 <div class="kecil">Session idle tetap dihitung Steel $0,10/jam, tapi tidak bikin session baru tiap tugas. Dilepas otomatis umur 12 menit / idle 4 menit / STOP / SUSPEND / LOGOUT / Feedback.</div>
 ${num("s_idle","Batas diam/maks sesi Steel (detik)",s.idle_session_detik,60,3600)}
 <div class="kecil">UA/viewport IG: bawaan Steel (cara lama yang berhasil), tidak diubah.</div>
 <h4>Keamanan &amp; istirahat</h4>
 ${num("s_istirahat","Istirahat Action Block (jam)",s.istirahat_action_block_jam,1,168)}
 ${chk("s_lanjut_auto","Lanjut otomatis setelah istirahat",s.lanjut_otomatis)}
 ${num("s_jeda_lanjut","Jeda tambahan sebelum lanjut (detik)",s.jeda_lanjut_detik,0,3600)}
 ${num("s_jeda_lapor","Jeda sebelum lapor selesai (detik)",s.jeda_lapor_detik,0,120)}
 ${num("s_batas_cek","Batas cek status tugas",s.batas_cek_status,1,10)}
 <div class="kecil">Abaikan pembatasan IG sengaja TIDAK ada: akun kena
 Action Block selalu istirahat.</div>
 <h4>Kuota token-bucket (opsional)</h4>
 ${chk("s_kuota_on","Kuota aktif (bawaan mati; cap/jeda tetap jalan)",s.kuota_aktif)}
 ${num("s_kuota_maks","Simpanan kuota maks",s.kuota_maks,0.5,100,0.5)}
 ${num("s_kuota_refill","Refill kuota per jam (aman 10, jangan 25)",s.kuota_refill_per_jam,0.1,100,0.1)}
 ${num("s_kuota_follow","Kuota Follow",s.kuota_follow,0.1,10,0.1)}
 ${num("s_kuota_like","Kuota Like",s.kuota_like,0.1,10,0.1)}
 ${num("s_kuota_min_like","Minimal kuota ambil Like",s.kuota_min_like,0,100,0.5)}
 <h4>Unfollow terjadwal (bawaan mati, belum terbukti live)</h4>
 ${chk("s_unfollow_on","Unfollow otomatis aktif",s.unfollow_aktif)}
 ${num("s_unfollow_jam","Jam unfollow (0-23)",s.unfollow_jam,0,23)}
 ${num("s_unfollow_durasi","Durasi unfollow (menit)",s.unfollow_durasi_menit,1,720)}
 ${num("s_unfollow_gelombang","Akun/target per gelombang",s.unfollow_per_gelombang,1,100)}
 ${num("s_unfollow_jeda_gelombang","Jeda gelombang (detik)",s.unfollow_jeda_gelombang_detik,0,7200)}
 ${num("s_unfollow_min","Jeda antar-unfollow min (detik)",s.unfollow_jeda_min_detik,5,3600)}
 ${num("s_unfollow_max","Jeda antar-unfollow maks (detik)",s.unfollow_jeda_max_detik,5,3600)}
 <label>Whitelist unfollow (username dipisah koma, tidak akan di-unfollow)</label>
 <input id="s_unfollow_whitelist" value="${esc(s.unfollow_whitelist)}">
 <div class="kecil">Hanya unfollow hasil follow panel ini yang umurnya
 &gt;24 jam. Coba 1 akun dulu sebelum dinyalakan luas.</div>
 <h4>Surfing (bawaan mati, belum aktif live)</h4>
 ${chk("s_surfing_on","Surfing 24 jam (setting saja, belum jalan)",s.surfing_aktif)}
 ${num("s_surfing_jeda","Jeda cek ulang surfing (detik)",s.surfing_jeda_cek_detik,5,3600)}
 <h4>Otomatisasi &amp; log</h4>
 ${chk("s_auto_start","Bot jalan otomatis saat panel aktif",s.auto_start)}
 ${chk("s_auto_restart","Restart otomatis jika worker berhenti tak terduga",s.auto_restart)}
 ${num("s_jeda_restart","Jeda restart (detik)",s.jeda_restart_detik,1,600)}
 ${num("s_batas_log","Batas baris log",s.batas_log,100,10000,100)}
 ${num("s_tz","Offset timezone (jam, WIB=7)",s.offset_timezone_jam,-12,14,0.5)}
 <h4>Dompet &amp; Biaya Steel</h4>
 ${chk("s_wd","Auto WD &gt; $0.10",s.wd_auto)}
 <label>Saldo Wallet Steel terakhir $ (manual dari steel.dev)</label>
 <input id="s_wallet" type="number" step="0.01" value="${s.steel_wallet_last||""}">
 <h4>Proxy rotate (opsional — bawaan MATI, coba tanpa proxy dulu)</h4>
 ${chk("s_proxy_on","Proxy NYALA",s.proxy_on)}
 <label>Proxy lengkap (tempel dari provider: user:pass@host:port atau host:port:user:pass atau socks5://user:pass@host:port; kosongkan kalau isi manual di bawah)</label>
 <input id="s_proxy_raw" type="password" autocomplete="off" placeholder="tempel proxy lengkap (tersembunyi)">
 <div class="acts"><button onclick="aksi('cek_proxy')">CEK PROXY SEMUA AKUN</button></div>
 ${sel("s_pscheme","Scheme proxy",s.proxy_scheme,[["http","http"],["https","https"],["socks5","socks5"]])}
 <label>Host proxy (tanpa scheme/port)</label><input id="s_phost" value="${esc(s.proxy_host)}">
 <label>Port proxy</label><input id="s_pport" type="number" value="${s.proxy_port}">
 <label>Username proxy</label><input id="s_puser" value="${esc(s.proxy_user)}">
 <label>&lt;&lt;&lt; ISI PASSWORD PROXY DI SINI &gt;&gt;&gt; ${s.proxy_pass_set?"(sudah terisi)":""}</label>
 <input id="s_ppass" type="password" autocomplete="off">
 <div class="acts"><button class="primary" onclick="simpanSetting()">SIMPAN SETTING</button>
 <button class="stop" onclick="if(confirm('Kembalikan semua setting ke bawaan? API key & password proxy tetap.'))aksi('reset_setting')">RESET KE BAWAAN</button></div></div>
 <div class="panel"><h3>Backup akun + setting + riwayat</h3>
 <p class="kecil">File export = akses login akun (cookie pr.social + full cookie IG/sessionid).
 API key Steel &amp; password proxy tidak ikut.</p>
 <div class="acts"><button onclick="exportAkun()">EXPORT</button></div>
 <label>Import file backup panel lama (JSON / ZIP berpassword)</label>
 <input id="b_file" type="file" accept=".json,.zip,application/json,application/zip" onchange="pilihImport(this)">
 <label>&lt;&lt;&lt; ISI PASSWORD BACKUP PANEL LAMA DI SINI &gt;&gt;&gt; (kalau backup berpassword)</label>
 <input id="b_pass" type="password" autocomplete="off" value="${esc(importPass)}" oninput="importPass=this.value">
 <div id="b_status" class="kecil" style="margin:8px 0">${esc(importStatus)}</div>
 <div class="acts"><button id="b_btn" class="primary" ${importBusy?"disabled":""} onclick="importAkun()">${importBusy?"MENGIMPORT...":"IMPORT FILE ITU"}</button></div></div>`;}
async function simpanSetting(){
 const v=id=>$(id).value,n=id=>+$(id).value,c=id=>$(id).checked;
 const j=await api("/api/setting",{
 steel_api_key:v("s_key"),mode_akun:v("s_mode"),jenis_tugas:v("s_jenis"),
 paralel:n("s_paralel"),stagger_detik:n("s_stagger"),pacing_global_detik:n("s_pacing"),max_jam:n("s_jam"),max_hari:n("s_hari"),
 jeda_menit:n("s_jeda"),jeda_aman_detik:n("s_jeda_aman"),
 tahan_tugas_detik:n("s_tahan"),jeda_cek_kosong_detik:n("s_cek_kosong"),
 pr_base_url:v("s_pr_url"),pr_login_timeout_ms:n("s_pr_timeout"),
 pr_ua:v("s_pr_ua"),tunggu_follow_ms:n("s_tunggu_follow"),
 tunggu_like_ms:n("s_tunggu_like"),retry_tugas:n("s_retry"),klik_timeout_ms:n("s_klik_timeout"),
 batalkan_macet_awal:c("s_batal_macet"),hemat_media:false,
 screenshot_sebelum_follow:c("s_screenshot"),
 idle_session_detik:n("s_idle"),reuse_session_detik:n("s_reuse"),
 istirahat_action_block_jam:n("s_istirahat"),
 lanjut_otomatis:c("s_lanjut_auto"),jeda_lanjut_detik:n("s_jeda_lanjut"),
 jeda_lapor_detik:n("s_jeda_lapor"),batas_cek_status:n("s_batas_cek"),
 kuota_aktif:c("s_kuota_on"),kuota_maks:n("s_kuota_maks"),
 kuota_refill_per_jam:n("s_kuota_refill"),kuota_follow:n("s_kuota_follow"),
 kuota_like:n("s_kuota_like"),kuota_min_like:n("s_kuota_min_like"),
 unfollow_aktif:c("s_unfollow_on"),unfollow_jam:n("s_unfollow_jam"),
 unfollow_durasi_menit:n("s_unfollow_durasi"),
 unfollow_per_gelombang:n("s_unfollow_gelombang"),
 unfollow_jeda_gelombang_detik:n("s_unfollow_jeda_gelombang"),
 unfollow_jeda_min_detik:n("s_unfollow_min"),
 unfollow_jeda_max_detik:n("s_unfollow_max"),
 unfollow_whitelist:v("s_unfollow_whitelist"),
 surfing_aktif:c("s_surfing_on"),
 surfing_jeda_cek_detik:n("s_surfing_jeda"),
 auto_start:c("s_auto_start"),auto_restart:c("s_auto_restart"),
 jeda_restart_detik:n("s_jeda_restart"),batas_log:n("s_batas_log"),
 offset_timezone_jam:n("s_tz"),wd_auto:c("s_wd"),
 steel_wallet_last:n("s_wallet")||0,
 proxy_on:c("s_proxy_on"),proxy_raw:v("s_proxy_raw"),proxy_scheme:v("s_pscheme"),proxy_host:v("s_phost"),
 proxy_port:n("s_pport"),proxy_user:v("s_puser"),
 proxy_pass:v("s_ppass")});
 if(j._status>=200&&j._status<300)hapusDirty("s_");muat(true);}
async function exportAkun(){
 const j=await api("/api/export",{});
 if(!j.data)return;
 const blob=new Blob([JSON.stringify(j.data,null,2)],{type:"application/json"});
 const a=document.createElement("a");a.href=URL.createObjectURL(blob);
 a.download="panel-steel-backup.json";a.click();}
function setImportStatus(t){importStatus=t;const el=$("b_status");
 if(el)el.textContent=t;}
async function pilihImport(input){importFile=input.files[0]||null;
 if(!importFile){setImportStatus("Belum ada file dipilih.");return;}
 if(importFile.name.toLowerCase().endsWith(".zip")){
  setImportStatus("File ZIP dipilih: "+importFile.name+" \u2014 isi PASSWORD BACKUP di bawah, lalu IMPORT FILE ITU.");return;}
 try{const j=JSON.parse(await importFile.text());
  const rows=Array.isArray(j)?j:j.accounts;
  if(Array.isArray(rows))setImportStatus("File dipilih: "+importFile.name+" \u2014 "+rows.length+" akun. Tekan IMPORT FILE ITU.");
  else setImportStatus("File dipilih: "+importFile.name+" \u2014 format accounts tidak ketemu, import akan ditolak.");
 }catch(e){setImportStatus("File dipilih: "+importFile.name+" \u2014 BUKAN JSON valid: "+e.message);}}
async function importAkun(){
 const f=importFile||($("b_file")&&$("b_file").files[0]);
 if(!f){setImportStatus("Pilih file JSON dulu.");return;}
 if(importBusy)return;importBusy=true;gambar();
 setImportStatus("Mengimport "+f.name+" ... jangan tutup halaman.");
 try{
  const buf=new Uint8Array(await f.arrayBuffer());let bin="";
  for(let i=0;i<buf.length;i+=8192)bin+=String.fromCharCode.apply(null,buf.subarray(i,i+8192));
  const pw=($("b_pass")&&$("b_pass").value)||importPass||"";
  const j=await api("/api/import",{data_b64:btoa(bin),filename:f.name,
   backup_password:pw});
  if(j._status>=200&&j._status<300){importFile=null;importPass="";delete dirtyInputs.b_pass;
   setImportStatus("\u2705 "+(j.pesan||"Import selesai."));}
  else setImportStatus("\u274c Import GAGAL: "+(j.pesan||("HTTP "+j._status)));
 }catch(e){setImportStatus("\u274c Import GAGAL: "+e.message);}
 importBusy=false;await muat(true);
 const el=$("b_status");if(el)el.textContent=importStatus;}
function inputSedangDipakai(){
 const aktif=document.activeElement;
 const fokusInput=!!(aktif&&aktif.id&&
  ["INPUT","TEXTAREA","SELECT"].includes(aktif.tagName));
 return fokusInput||Object.keys(dirtyInputs).length>0||
  !!importFile||importBusy;}
function gambar(paksa){
 if(!data||!data.stats)return;
 const aktif=document.activeElement;
 const fokus=aktif&&aktif.id?{id:aktif.id,awal:aktif.selectionStart,akhir:aktif.selectionEnd}:null;
 const st=data.stats;
 const sis=$("sistem");
 sis.textContent=st.running?"Sistem berjalan":"Sistem berhenti";
 sis.className="pill"+(st.running?" on":"");
 $("atas").innerHTML=`<div class="hero"><div class="k">TOTAL SALDO</div>
 <div class="saldo">$${st.saldo.toFixed(4)}</div>
 <div class="sub">${st.total} akun · ${esc(data.settings.jenis_tugas)} ·
 mode ${esc(data.settings.mode_akun)} · auto WD &gt; $0.10 ·
 penghasilan hari ini $${(st.earn_today||0).toFixed(4)} ·
 ${st.feedback} Feedback · ${st.suspend} Suspend · ${st.logout||0} Logout</div>
 ${st.circuit_until&&st.circuit_until>Date.now()/1000?`<div class="warn">Jeda otomatis pr.social (backoff/circuit breaker) sampai ${new Date(st.circuit_until*1000).toLocaleString("id-ID")}, lanjut sendiri sesudahnya.</div>`:""}</div>
 <div class="stats">
 <div class="stat"><div class="k">Aktif</div><b>${st.aktif}</b></div>
 <div class="stat"><div class="k">STOP</div><b>${st.stop}</b></div>
 <div class="stat"><div class="k">Macet</div><b>${st.macet}</b></div>
 <div class="stat"><div class="k">Feedback</div><b>${st.feedback}</b></div>
 <div class="stat"><div class="k">Suspend</div><b>${st.suspend}</b></div>
 <div class="stat"><div class="k">Logout</div><b>${st.logout||0}</b></div></div>`;
 const tabs=[["akun","Akun",data.accounts.filter(a=>a.tab==="akun").length],
  ["feedback","Feedback",st.feedback],["suspend","Suspend",st.suspend],
  ["logout","STOP/LOGOUT",st.logout||0],
  ["dompet","Dompet",null],["wd","Log WD",data.wd_log.length],
  ["riwayat","Riwayat",data.events.length],
  ["biaya","Biaya Steel",null],["setting","Setting",null]];
 $("tabs").innerHTML=tabs.map(([k,label,n])=>
  `<button class="${tab===k?"on":""}" onclick="tab='${k}';gambar(true)">${label}${
   n===null?"":` <span class="count">${n}</span>`}</button>`).join("");
 $("bawah").textContent=st.running?`${st.aktif} akun jalan`:"Sistem berhenti";
 // Polling TIDAK rerender isi saat user mengetik / ada input dirty:
 // statistik di atas + tab + status bawah saja yang diperbarui.
 // Ini mencegah semua input teks glitch/kehilangan fokus tiap 5 detik.
 if(!paksa&&inputSedangDipakai()&&$("isi").innerHTML.trim())return;
 $("isi").innerHTML=
  tab==="akun"?daftarAkun("akun"):
  tab==="feedback"?daftarAkun("feedback"):
  tab==="suspend"?daftarAkun("suspend"):
  tab==="logout"?daftarAkun("logout"):
  tab==="dompet"?tabDompet():tab==="wd"?tabWD():tab==="riwayat"?tabRiwayat():
  tab==="biaya"?tabBiaya():tabSetting();
 pulihkanDirty(fokus);
}
muat(true);setInterval(()=>{if(!document.hidden)muat();},5000);
// Countdown live tiap 1 detik TANPA rerender (input tidak glitch):
setInterval(()=>{document.querySelectorAll("[data-wake]").forEach(el=>{
 el.textContent=sisaDetik(parseFloat(el.dataset.wake));});},1000);
</script></body></html>"""

LOGIN_HTML = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login Panel Steel</title><style>
body{font-family:system-ui,sans-serif;background:#0d1117;color:#edf2f7;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.box{background:#151b25;border:1px solid #273142;border-radius:16px;padding:24px;width:320px}
input{width:100%;box-sizing:border-box;padding:11px;border-radius:10px;
border:1px solid #273142;background:#11161f;color:#edf2f7;margin:8px 0}
button{width:100%;padding:12px;border:0;border-radius:10px;background:#34d399;
color:#06281c;font-weight:800;cursor:pointer}.err{color:#fb7185;font-size:13px}
</style></head><body><form class="box" method="post" action="/login">
<h2>Panel Steel</h2><div class="err">__ERR__</div>
<input type="password" name="password" placeholder="Password dashboard" autofocus>
<button>LOGIN</button></form></body></html>"""


def apply_setting(body):
    s = ENGINE.store.settings
    if str(body.get("proxy_raw") or "").strip():
        parsed = eng.parse_proxy(body["proxy_raw"])
        body = dict(body, **parsed)
        if parsed["proxy_pass"]:
            body["proxy_pass"] = parsed["proxy_pass"]
    rahasia = {k: s.get(k) or ([] if k == "steel_api_keys" else "")
               for k in eng._SECRET_KEYS}
    baru = eng.clean_settings(body, s)
    baru.update(rahasia)
    if str(body.get("steel_api_key") or "").strip():
        baru["steel_api_keys"] = eng.steel_keys(
            {"steel_api_keys": body["steel_api_key"]})
        baru["steel_api_key"] = baru["steel_api_keys"][0]
    if str(body.get("proxy_pass") or "").strip():
        baru["proxy_pass"] = str(body["proxy_pass"]).strip()
    if body.get("steel_wallet_last") is not None:
        try:
            wallet = float(body["steel_wallet_last"] or 0)
        except (TypeError, ValueError):
            wallet = 0
        if wallet != float(s.get("steel_wallet_last") or 0):
            total = sum(float(a.get("steel_credits") or 0)
                        for a in ENGINE.store.accounts)
            baru["steel_wallet_last"] = wallet
            baru["steel_wallet_baseline"] = total
    err_proxy = eng.proxy_format_error(baru)
    if err_proxy:
        raise ValueError("Setting proxy tidak disimpan: " + err_proxy)
    ENGINE.store.settings = baru
    ENGINE.pr.settings = baru
    if not baru.get("proxy_on"):
        # Proxy dimatikan: sisa istirahat PROXY GAGAL lama semua
        # akun dibersihkan + worker yang tidur bangun (wake_check).
        ENGINE.bersihkan_sisa_proxy_semua(simpan=False)
    ENGINE.store.save()
    ENGINE.refresh_semaphore()
    perlu = -(-eng.clamp_paralel(baru.get("paralel")) // eng.STEEL_PER_KEY)
    stok = len(eng.steel_keys(baru))
    peringatan = ""
    try:
        if int(body.get("paralel") or 0) > eng.PARALEL_MAKS:
            peringatan = (f" Paralel {body.get('paralel')} di-clamp "
                          f"ke {baru['paralel']} (maks {eng.PARALEL_MAKS}).")
    except (TypeError, ValueError):
        pass
    return "Setting tersimpan." + peringatan + (
        f" Stok API key Steel: {stok} (butuh minimal {perlu} untuk "
        f"paralel {eng.clamp_paralel(baru.get('paralel'))})."
        if stok else " API key Steel belum diisi.")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _kirim(self, code, body, ctype="application/json", headers=None):
        raw = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200, headers=None):
        self._kirim(code, json.dumps(obj), headers=headers)

    def _session(self):
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == "panel_session" and v in SESSIONS:
                    return v, SESSIONS[v]
        return None, None

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(min(n, 5_000_000)) if n else b""
        ctype = self.headers.get("Content-Type") or ""
        if "application/x-www-form-urlencoded" in ctype:
            from urllib.parse import parse_qs
            return {k: v[0] for k, v in
                    parse_qs(raw.decode("utf-8", "ignore")).items()}
        try:
            return json.loads(raw or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        path = urlparse(self.path).path
        sid, sess = self._session()
        if path == "/api/status":
            if not sess:
                return self._json({"pesan": "Login dulu."}, 401)
            out = ENGINE.public_status()
            out["csrf"] = sess["csrf"]
            return self._json(out)
        if not sess:
            return self._kirim(200, LOGIN_HTML.replace("__ERR__", ""),
                                "text/html; charset=utf-8")
        return self._kirim(200, HTML, "text/html; charset=utf-8")

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()
        if path == "/login":
            ip = self.client_address[0]
            now = time.time()
            with LOCK:
                gagal = [t for t in GAGAL_LOGIN.get(ip, [])
                         if now - t < 300]
                GAGAL_LOGIN[ip] = gagal
            if len(gagal) >= 5:
                return self._kirim(
                    429, LOGIN_HTML.replace(
                        "__ERR__", "Terlalu banyak gagal login, tunggu 5 menit."),
                    "text/html; charset=utf-8")
            pw = str(body.get("password") or "")
            if PASSWORD and hmac.compare_digest(pw, PASSWORD):
                sid = secrets.token_urlsafe(32)
                with LOCK:
                    SESSIONS[sid] = {"csrf": secrets.token_urlsafe(24),
                                     "time": now}
                    GAGAL_LOGIN.pop(ip, None)
                return self._kirim(302, b"", headers={
                    "Location": "/",
                    "Set-Cookie": f"panel_session={sid}; HttpOnly; "
                                  "SameSite=Lax; Path=/"})
            with LOCK:
                GAGAL_LOGIN.setdefault(ip, []).append(now)
            return self._kirim(401, LOGIN_HTML.replace(
                "__ERR__", "Password salah."), "text/html; charset=utf-8")
        sid, sess = self._session()
        if not sess:
            return self._json({"pesan": "Login dulu."}, 401)
        if not hmac.compare_digest(self.headers.get("X-CSRF") or "",
                                   sess["csrf"]):
            return self._json({"pesan": "CSRF tidak cocok, refresh halaman."},
                              403)
        try:
            if path == "/api/logout":
                with LOCK:
                    SESSIONS.pop(sid, None)
                return self._json({"pesan": "Logout."})
            if path == "/api/tambah":
                a = ENGINE.add_account(
                    body.get("nama"), body.get("cookie"),
                    body.get("sessionid"),
                    body.get("steel_profile_id") or "",
                    body.get("ua") or "",
                    ig_cookie_text=body.get("ig_cookie") or "")
                return self._json({"pesan": f"[{a['nama']}] tersimpan "
                                            f"({eng.account_state(a)})."})
            if path == "/api/aksi":
                aksi, nama = body.get("aksi"), body.get("nama") or ""
                fn = {"start": lambda: ENGINE.start(nama),
                      "stop": lambda: ENGINE.stop(nama),
                      "start_all": ENGINE.start_all,
                      "start_ulang": ENGINE.start_ulang,
                      "stop_all": ENGINE.stop_all,
                      "cek": ENGINE.cek,
                      "hapus": lambda: ENGINE.delete_account(nama),
                      "reset": lambda: ENGINE.reset_parkir(nama),
                      "recheck": lambda: ENGINE.recheck_manual(nama),
                      "ganti_ip": lambda: ENGINE.ganti_ip(nama),
                      "cek_proxy": lambda: ENGINE.cek_proxy(nama),
                      "cek_ig": lambda: ENGINE.recheck_manual(nama),
                      "refresh_wallet": lambda: ENGINE.refresh_wallet(nama),
                      "wd_manual": lambda: ENGINE.wd_manual(nama),
                      "hapus_semua": ENGINE.hapus_semua,
                      "reset_setting": ENGINE.reset_settings}.get(aksi)
                if not fn:
                    return self._json({"pesan": "Aksi tidak dikenal."}, 400)
                return self._json({"pesan": fn()})
            if path == "/api/setting":
                return self._json({"pesan": apply_setting(body)})
            if path == "/api/export":
                return self._json({"pesan": "Export siap diunduh.",
                                   "data": ENGINE.export_data()})
            if path == "/api/import":
                baru, ganti = ENGINE.import_data(
                    body.get("text") or "",
                    password=body.get("backup_password") or "",
                    filename=body.get("filename") or "",
                    data_b64=body.get("data_b64") or "")
                return self._json(
                    {"pesan": f"Import selesai: {baru} baru, {ganti} diganti."})
            return self._json({"pesan": "Tidak ketemu."}, 404)
        except ValueError as e:
            return self._json({"pesan": str(e)}, 400)
        except Exception as e:
            return self._json(
                {"pesan": f"Error: {type(e).__name__}: {e}"}, 500)


def main():
    if not PASSWORD:
        raise SystemExit(
            "DASHBOARD_PASSWORD belum diisi di .env — panel tidak jalan "
            "tanpa password. Jalankan bash install.sh atau isi .env.")
    if BIND == "0.0.0.0":
        print("Dashboard publik 0.0.0.0 (HTTP, password wajib; "
              "jangan sebar IP+password).", flush=True)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"Panel Steel baru jalan di http://{BIND}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
