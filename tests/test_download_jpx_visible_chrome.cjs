'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const os=require('node:os');
const app=require('../scripts/download_jpx_visible_chrome.cjs');

function temp(fn) {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'jpx-browser-test-'));
  try {return fn(dir)} finally {fs.rmSync(dir,{recursive:true,force:true})}
}
test('date is strictly ISO',()=>{
  assert.equal(app.dayInfo('2026-10-20').compact,'20261020');
  for(const value of ['20261020','2026-10-1','2026/10/20','../../home','2026-02-30','2026-13-01','2026-00-01',null,'']){
    assert.throws(()=>app.dayInfo(value),/INVALID_DAY/);
  }
});
test('leap-day calendar validity',()=>{
  assert.equal(app.dayInfo('2024-02-29').month,'202402');
  assert.throws(()=>app.dayInfo('2026-02-29'),/INVALID_DAY/);
});
test('JPX URL path can only be derived from a valid day',()=>{
  assert.equal(app.officialRelative(app.dayInfo('2026-10-20')),'/automation/markets/statistics-equities/daily/files/202610/stq_20261020.pdf');
});
test('safe 0600 PDF passes',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.concat([Buffer.from('%PDF-1.5\n'),Buffer.alloc(300)]),{mode:0o600});
  assert.ok(app.fileSafe(file).size>100);
}));
test('invalid PDF magic rejected',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.alloc(300),{mode:0o600});
  assert.throws(()=>app.fileSafe(file),/NOT_PDF/);
}));
test('small PDF rejected',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.from('%PDF'),{mode:0o600});
  assert.throws(()=>app.fileSafe(file),/UNSAFE_DOWNLOAD/);
}));
test('oversized PDF rejected before parsing',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.from('%PDF-1.5'));
  fs.truncateSync(file,8*1024*1024+1);
  fs.chmodSync(file,0o600);
  assert.throws(()=>app.fileSafe(file),/UNSAFE_DOWNLOAD/);
}));
test('file symlink rejected',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.concat([Buffer.from('%PDF'),Buffer.alloc(300)]),{mode:0o600});
  const link=path.join(dir,'link');fs.symlinkSync(file,link);
  assert.throws(()=>app.fileSafe(link),/UNSAFE_DOWNLOAD/);
}));
test('hardlinked PDF rejected',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.concat([Buffer.from('%PDF'),Buffer.alloc(300)]),{mode:0o600});
  fs.linkSync(file,path.join(dir,'other'));
  assert.throws(()=>app.fileSafe(file),/UNSAFE_DOWNLOAD/);
}));
test('group writable PDF rejected',()=>temp(dir=>{
  const file=path.join(dir,'pdf');
  fs.writeFileSync(file,Buffer.concat([Buffer.from('%PDF'),Buffer.alloc(300)]),{mode:0o600});
  fs.chmodSync(file,0o664);
  assert.throws(()=>app.fileSafe(file),/UNSAFE_DOWNLOAD/);
}));
test('proper private directory accepted',()=>temp(dir=>{
  fs.chmodSync(dir,0o700);
  assert.doesNotThrow(()=>app.dirSafe(dir));
}));
test('writable directory rejected',()=>temp(dir=>{
  fs.chmodSync(dir,0o777);
  assert.throws(()=>app.dirSafe(dir),/UNSAFE_DIRECTORY/);
}));
test('directory symlink rejected',()=>temp(dir=>{
  const link=dir+'-link';
  fs.symlinkSync(dir,link,'dir');
  try {assert.throws(()=>app.dirSafe(link),/UNSAFE_DIRECTORY/)}
  finally {fs.unlinkSync(link)}
}));
test('ordinary file cannot be a download directory',()=>temp(dir=>{
  const f=path.join(dir,'normal');fs.writeFileSync(f,'nothing');
  assert.throws(()=>app.dirSafe(f),/UNSAFE_DIRECTORY/);
}));


test('new day without local sources is eligible for listing lookup',()=>temp(dir=>{
  assert.equal(app.preexistingLocal(app.dayInfo('2026-10-19'),dir),null);
}));
test('canonical PDF presence suppresses duplicate browser acquisition',()=>temp(dir=>{
  const day=app.dayInfo('2026-10-19');
  const folder=path.join(dir,'data','outcome_input','manual_jpx');
  fs.mkdirSync(folder,{recursive:true});
  fs.writeFileSync(path.join(folder,'stq_20261019.pdf'),'already acquired');
  assert.equal(app.preexistingLocal(day,dir),'REVIEW_EXISTING_CANONICAL');
}));
test('previous intake or dangling link requires review, never overwrite',()=>temp(dir=>{
  const day=app.dayInfo('2026-10-19');
  const intake=path.join(dir,'local_results','manual_jpx_inbox',day.day);
  fs.mkdirSync(intake,{recursive:true});
  assert.equal(app.preexistingLocal(day,dir),'REVIEW_EXISTING_INBOX');
  fs.rmdirSync(intake);
  fs.symlinkSync('missing-bundle',intake);
  assert.equal(app.preexistingLocal(day,dir),'REVIEW_EXISTING_INBOX');
}));
