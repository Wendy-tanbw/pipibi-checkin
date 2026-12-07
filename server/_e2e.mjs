const BASE = 'http://127.0.0.1:8011';
let pass=0, fail=0;
const a=(c,m)=>{ if(c){pass++;console.log('PASS:',m);}else{fail++;console.log('FAIL:',m);} };

// 1. 健康检查
let r = await fetch(BASE+'/api/health'); let j = await r.json();
a(j.ok && j.org==='pipibi培训系统', '健康检查 + 机构名');

// 2. 错误密码
r = await fetch(BASE+'/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:'wrong'})});
j = await r.json(); a(!j.ok, '错误密码被拒');

// 3. 正确密码
r = await fetch(BASE+'/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:'pipibi2026'})});
j = await r.json(); const token=j.token; a(!!token, '正确密码登录拿到 token');

// 4. 无 token 拉快照被拒
r = await fetch(BASE+'/api/snapshot'); j = await r.json(); a(!j.ok, '无 token 拒绝');

// 5. 拉空快照（从零开始）
const api=(p)=>p+(p.includes('?')?'&':'?')+'token='+encodeURIComponent(token);
r = await fetch(BASE+api('/api/snapshot')); j = await r.json();
a(j.ok && j.data.users.length===1 && j.data.users[0].role==='admin', '空库只有管理员');
a(j.data.classes.length===0 && j.data.records.length===0, '空库无班级无记录');

// 6. 模拟前端同步一份完整数据（管理员+老师+学生+班级+记录+成长+通知+专辑）
const payload={
  users:[
    {id:'a1',role:'admin',name:'管理员',account:'admin',password:'123456'},
    {id:'t1',role:'teacher',name:'王老师',account:'王老师',password:'123456'},
    {id:'s1',role:'student',name:'张小明',account:'张小明',password:'123456',phone:'13800000100',studentId:'2026001',classId:'c1',totalLessons:40}
  ],
  classes:[{id:'c1',name:'一班',teacherId:'t1',course:{unitId:'U3',lesson:2},sort:0}],
  records:[{id:'r1',studentId:'s1',studentName:'张小明',date:'2026-11-29',subject:'Unit 3: Animals · 第2节',unitId:'U3',lesson:2,teacher:'王老师',teacherId:'t1',classId:'c1',startTime:'09:00',endTime:'10:00',duration:60}],
  notices:[{id:'n1',targetRole:'student',targetId:'s1',type:'checkin',title:'签到成功',date:'2026-11-29',lines:[{label:'课程',value:'Unit 3'}],read:0}],
  growthPosts:[{id:'p1',studentId:'s1',date:'2026-11-29',text:'上课认真',author:'王老师',favBy:[]}],
  albums:[{id:'al1',studentId:'s1',title:'成长专辑',date:'2026-11-29',mediaCount:20,postIds:['p1']}]
};
r = await fetch(BASE+api('/api/sync'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
j = await r.json(); a(j.ok,'全量同步成功');

// 7. 再拉快照验证数据落地（模拟另一台设备）
r = await fetch(BASE+api('/api/snapshot')); j = await r.json();
const d=j.data;
a(d.users.length===3,'3个用户');
a(d.classes.length===1 && JSON.parse(d.classes[0].course).unitId==='U3','班级课程进度 U3');
a(d.records.length===1 && d.records[0].duration===60,'签到记录 60 分钟');
a(d.records[0].student_name==='张小明','记录学生姓名正确');
a(d.growthPosts.length===1 && d.growthPosts[0].text==='上课认真','成长记录正确');
a(Array.isArray(d.growthPosts[0].favBy),'favBy 是数组');
a(d.albums.length===1 && d.albums[0].postIds[0]==='p1','专辑 postIds 正确');
a(d.notices.length===1 && Array.isArray(JSON.parse(d.notices[0].lines)),'通知 lines 正确');

// 8. 单个增量写入（签到）
r = await fetch(BASE+api('/api/checkin'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({record:{id:'r2',studentId:'s1',studentName:'张小明',date:'2026-11-30',subject:'Unit 3: Animals · 第3节',duration:60}})});
j = await r.json(); a(j.ok,'单条签到写入');
r = await fetch(BASE+api('/api/snapshot')); j = await r.json();
a(j.data.records.length===2,'增量后 2 条记录');

// 9. 删除签到
r = await fetch(BASE+api('/api/checkin/delete'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ids:['r2']})});
j = await r.json(); a(j.ok,'删除签到');
r = await fetch(BASE+api('/api/snapshot')); j = await r.json();
a(j.data.records.length===1,'删除后 1 条记录');

// 10. 静态页面可访问
r = await fetch(BASE+'/'); const txt = await r.text();
a(r.ok && txt.includes('pipibi培训系统'),'前端页面可访问');

console.log('RESULT pass='+pass+' fail='+fail);
process.exit(fail?1:0);
