#!/usr/bin/env node
'use strict';

// Browser-only JPX downloader. Never uses fetch, curl, HTTP libraries, or APIs.
// The official listing is verified in a visible Chrome window before a separate
// visible Chrome window downloads a PDF. Admission remains a separate step.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const cp = require('node:child_process');
const crypto = require('node:crypto');
const { chromium } = require(path.join(os.homedir(), '.local/share/mcp-superassistant-playwright/node_modules/playwright-core'));

const ROOT = path.resolve(__dirname, '..');
const HOME = os.homedir();
const DOWNLOADS = path.join(HOME, 'ダウンロード');
const LISTING = 'https://www.jpx.co.jp/markets/statistics-equities/daily/';
const CHROME = '/usr/bin/google-chrome';
const PYTHON = path.join(ROOT, '.venv/bin/python');
const MAX = 8 * 1024 * 1024;
const BROWSER_ARGS = [
  '--ozone-platform=wayland', '--no-first-run', '--no-default-browser-check',
  '--disable-default-apps', '--disable-extensions', '--disable-background-networking',
];
const guiEnv = () => Object.assign({}, process.env, {
  XDG_RUNTIME_DIR: '/run/user/1000', WAYLAND_DISPLAY: 'wayland-0',
  DBUS_SESSION_BUS_ADDRESS: 'unix:path=/run/user/1000/bus', DISPLAY: ':0',
});

function dayInfo(day) {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) throw Error('INVALID_DAY');
  const dt = new Date(day + 'T00:00:00Z');
  if (Number.isNaN(dt.valueOf()) || dt.toISOString().slice(0, 10) !== day) throw Error('INVALID_DAY');
  return {
    day, compact: day.replaceAll('-', ''), month: day.slice(0,4)+day.slice(5,7),
    rowDate: day.replaceAll('-', '/'),
  };
}
function officialRelative(info) {
  return '/automation/markets/statistics-equities/daily/files/' +
    info.month + '/stq_' + info.compact + '.pdf';
}
function safeSummary(status, day, more={}) {
  console.log(JSON.stringify(Object.assign({status, target_day:day}, more)));
}
function dirSafe(p) {
  const st = fs.lstatSync(p);
  if (!st.isDirectory() || st.isSymbolicLink() || st.uid !== process.getuid() ||
      (st.mode & 0o022) !== 0) throw Error('UNSAFE_DIRECTORY');
}
function fileSafe(p) {
  const s = fs.lstatSync(p);
  if (!s.isFile() || s.isSymbolicLink() || s.uid !== process.getuid() ||
      s.nlink !== 1 || (s.mode & 0o022) !== 0 || s.size < 100 ||
      s.size > MAX) throw Error('UNSAFE_DOWNLOAD');
  const fd = fs.openSync(p, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    const magic = Buffer.alloc(4);
    if (fs.readSync(fd,magic,0,4,0)!==4 || magic.toString()!=='%PDF') throw Error('NOT_PDF');
  } finally {fs.closeSync(fd);}
  return s;
}
async function verifyListing(info) {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'jpx-listing-chrome-'));
  fs.chmodSync(dir,0o700);
  let ctx;
  try {
    ctx=await chromium.launchPersistentContext(dir,{
      executablePath:CHROME, headless:false, acceptDownloads:false,
      args:BROWSER_ARGS, env:guiEnv(), timeout:16000,
    });
    const page=ctx.pages()[0] || await ctx.newPage();
    await page.goto(LISTING,{waitUntil:'domcontentloaded',timeout:22000});
    if (!page.url().startsWith(LISTING)) throw Error('LISTING_REDIRECTED');
    const href=officialRelative(info);
    const item=page.locator('a[href="'+href+'"]');
    await item.waitFor({state:'attached',timeout:18000});
    if(await item.count()!==1) throw Error('LINK_NOT_UNIQUE');
    const row=await item.locator('xpath=ancestor::tr').innerText();
    if (!row.includes(info.rowDate)) throw Error('LISTING_DAY_MISMATCH');
    const confirmed=await item.getAttribute('href');
    if (confirmed!==href) throw Error('LINK_MISMATCH');
    return new URL(confirmed,LISTING).href;
  } finally {
    if (ctx) await ctx.close().catch(()=>{});
    fs.rmSync(dir,{recursive:true,force:true});
  }
}
async function chromeDownload(url,file) {
  dirSafe(DOWNLOADS);
  if(fs.existsSync(file)) {fileSafe(file); return 'ALREADY_DOWNLOADED';}
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'jpx-pdf-chrome-'));
  fs.chmodSync(dir,0o700);
  const prefsDir=path.join(dir,'Default');
  fs.mkdirSync(prefsDir,{mode:0o700});
  fs.writeFileSync(path.join(prefsDir,'Preferences'),JSON.stringify({
    plugins:{always_open_pdf_externally:true},
    download:{default_directory:DOWNLOADS,prompt_for_download:false,directory_upgrade:true},
    browser:{has_seen_welcome_page:true},
  }),{mode:0o600,flag:'wx'});
  let chrome;
  try {
    chrome=cp.spawn(CHROME,[...BROWSER_ARGS,'--user-data-dir='+dir,url],{
      env:guiEnv(),detached:true,stdio:'ignore',
    });
    if (!chrome.pid) throw Error('CHROME_LAUNCH_FAILED');
    const limit=Date.now()+55000;
    let last='',stable=0;
    while(Date.now()<limit) {
      await new Promise(r=>setTimeout(r,650));
      if(!fs.existsSync(file)) continue;
      const st=fileSafe(file);
      const key=st.size+':'+st.mtimeMs;
      if(key===last)stable++;else stable=0;
      last=key;
      if(stable>=2)return 'DOWNLOADED';
    }
    throw Error('DOWNLOAD_TIMEOUT');
  } finally {
    if(chrome && chrome.pid) {
      try {process.kill(-chrome.pid,'SIGTERM');}catch{}
      await new Promise(r=>setTimeout(r,800));
      try {process.kill(-chrome.pid,'SIGKILL');}catch{}
    }
    fs.rmSync(dir,{recursive:true,force:true});
  }
}
function offlineImport(info) {
  const result=cp.spawnSync(PYTHON,['-B','-m','scripts.import_manual_jpx_offline','--day',info.day],{
    cwd:ROOT,env:Object.assign({},process.env,{PYTHONDONTWRITEBYTECODE:'1'}),encoding:'utf8',timeout:20000,
  });
  if(result.error || result.status!==0)throw Error('IMPORT_REJECTED');
  let obj;
  try{obj=JSON.parse(result.stdout);}catch{throw Error('IMPORT_INVALID_OUTPUT');}
  if(!['IMPORTED','ALREADY_IMPORTED'].includes(obj.status)||obj.target_day!==info.day)throw Error('IMPORT_INVALID_STATUS');
  return obj.status;
}
// Local assets predate this browser intake. Never redownload or auto-promote them.
// Existence is a reason to review/reuse, NOT evidence of a validated outcome.
function preexistingLocal(info, root=ROOT) {
  const basename='stq_'+info.compact+'.pdf';
  const canonical=path.join(root,'data','outcome_input','manual_jpx',basename);
  const intake=path.join(root,'local_results','manual_jpx_inbox',info.day);
  // lstat detects even a broken symlink: do not overwrite or retry it.
  if (fs.lstatSync(canonical,{throwIfNoEntry:false})) return 'REVIEW_EXISTING_CANONICAL';
  if (fs.lstatSync(intake,{throwIfNoEntry:false})) return 'REVIEW_EXISTING_INBOX';
  return null;
}
async function run(day) {
  const info=dayInfo(day);
  dirSafe(DOWNLOADS);
  const existing=preexistingLocal(info);
  if (existing) {safeSummary('SKIPPED',day,{reason:existing});return;}
  const url=await verifyListing(info);
  const file=path.join(DOWNLOADS,'stq_'+info.compact+'.pdf');
  const downloadStatus=await chromeDownload(url,file);
  const stats=fileSafe(file);
  const sha=crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
  const imported=offlineImport(info);
  safeSummary('SUCCESS',day,{browser_download:downloadStatus,import:imported,bytes:stats.size,sha256:sha});
}
module.exports={dayInfo,officialRelative,fileSafe,dirSafe,preexistingLocal,run};
if(require.main===module) {
  // Chrome inherits this; otherwise some Linux sessions produce writable 0664 PDFs.
  process.umask(0o077);
  const args=process.argv.slice(2);
  let day=null;
  try {
    if(args.length!==2 || args[0]!=='--day')throw Error('INVALID_ARGUMENTS');
    day=args[1];dayInfo(day);
    run(day).catch(e=>{safeSummary('FAILED',day,{reason:/^[A-Z_]+$/.test(e.message)?e.message:'BROWSER_OR_IO_ERROR'});process.exitCode=1;});
  }catch(e){safeSummary('FAILED',day,{reason:'INVALID_ARGUMENTS'});process.exitCode=1;}
}
