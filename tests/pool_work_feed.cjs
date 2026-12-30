// Run with node tests/pool_work_feed.cjs. No server or authentication required.
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict')
const html = fs.readFileSync('promptpilot/static/pool.html','utf8')
const controls = {
  period:{value:'1',selectedOptions:[{textContent:'24 часа'}]},scope:{value:'org/project'},
  includePolls:{checked:false},workStage:{value:''},workStatus:{value:''},workSummary:{},
  workRows:{},sharePeriod:{},shareBoard:{},moreWork:{},workNote:{}
}
const real = {repo:'org/project',number:42,started:900,finished:945,stage:'review'}
const s = {now:1000,stale:90,nodes:[{name:'private-machine'}],runs:[
 {...real,node:'private-machine',result:'ГОТОВО'},
 {...real,node:'private-machine',number:null,result:'ПУСТО'}
]}
const raw = {members:[{id:3,login:'private-person',used:1},{id:1,login:'probe21',revoked:true}],
 leaderboard:{'org/project':[{rank:1,login:'private-person',reports:4,drafts:1,accepted:4,pending:1}]},
 jobs:[{...real,number:50,state:'submitted',member:3},{...real,member:1,number:999},
 {...real,number:300,state:'queued',started:null,finished:null,member:null},
 {...real,repo:'other/project',number:800,member:3}]}
const context=vm.createContext({s,raw,states:{submitted:'Ждёт приёмки',queued:'Ожидает'},$:id=>controls[id],esc:String})
vm.runInContext(html.slice(html.indexOf('let workData='),html.indexOf('function initWork()'))+
  'workData={s,t:teamRows(raw)}; renderWork()',context)
const rows=()=>controls.workRows.innerHTML
assert.match(html,/id="shareBoard"/)
assert.equal(controls.shareBoard.innerHTML,'')
assert.match(rows(),/private-machine/)
assert.match(rows(),/@private-person/)
assert.match(rows(),/Ждёт приёмки/)
assert.doesNotMatch(rows(),/#999|#800|Нет заданий/)
vm.runInContext("sharing=true;renderWork()",context)
assert.match(controls.shareBoard.innerHTML,/Участник 1/)
assert.match(controls.shareBoard.innerHTML,/5 результатов/)
assert.doesNotMatch(controls.shareBoard.innerHTML,/private-|org\/project|href=/)
assert.doesNotMatch(rows(),/private-|org\/project|href=/)
assert.match(rows(),/Участник 1/)
assert.match(rows(),/ПК 1/)
vm.runInContext("workFilter='external';renderWork()",context)
assert.doesNotMatch(rows(),/#42/)
assert.match(rows(),/#300/)
controls.workStatus.value='pendingJob'
vm.runInContext("renderWork()",context)
assert.match(rows(),/#50/)
assert.doesNotMatch(rows(),/#300/)
controls.workStatus.value=''
controls.includePolls.checked=true
vm.runInContext("workFilter='own';renderWork()",context)
assert.match(rows(),/Нет заданий/)
vm.runInContext("sharing=false;renderWork()",context)
assert.equal(controls.shareBoard.innerHTML,'')
console.log('Work feed checks passed')
