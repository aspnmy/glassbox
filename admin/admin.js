

// ══════════ 工具目录（可选环节）══════════
async function loadToolset(){
  try{
    var r = await fetch('/admin/config');
    var d = await r.json();
    var g = (d.governance || d.config && d.config.governance) || {};
    if($('ts_url'))      $('ts_url').value      = g.toolsetUrl || '';
    if($('ts_name'))     $('ts_name').value     = g.toolsetName || '';
    if($('ts_sk'))       $('ts_sk').value       = g.toolsetSk || '';
    if($('ts_cache'))    $('ts_cache').value    = g.toolsetCacheSec || 3600;
    if($('ts_fallback')) $('ts_fallback').value = g.toolsetFallbackUrl || '';
    // 地址与名称都配了才自动测
    if(g.toolsetUrl && g.toolsetName) tsTest(true);
    else if(g.toolsetUrl) tsRenderState(false, '已配地址，但缺 toolset 名称');
    else tsRenderState(false, '未配置（不启用）');
  }catch(e){}
}

function tsRenderState(on, text){
  var el = $('ts_state');
  if(!el) return;
  el.innerHTML = on
    ? '<span style="color:var(--ok)">\u2713 ' + text + '</span>'
    : '<span style="color:var(--fg-dim)">' + text + '</span>';
}

async function tsTest(silent){
  var msg = $('ts_msg');
  var list = $('ts_list');
  var url = ($('ts_url').value || '').trim();
  var name = ($('ts_name').value || '').trim();
  var sk = ($('ts_sk').value || '').trim();
  var cache = parseInt($('ts_cache').value || '3600', 10);
  var fb = ($('ts_fallback') ? $('ts_fallback').value : '' || '').trim();

  // 先存配置（地址与名称都由用户填，组件不内置任何默认地址）
  try{
    await fetch('/admin/config', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({governance:{
        toolsetUrl: url, toolsetName: name, toolsetSk: sk,
        toolsetCacheSec: cache, toolsetFallbackUrl: fb,
        toolsetEnabled: true
      }})
    });
  }catch(e){}

  if(!url){
    tsRenderState(false, '未配置（不启用）');
    if(msg) msg.innerHTML = '<span style="color:var(--fg-dim)">'
      + '未配置网关地址，使用客户端内置工具</span>';
    if(list) list.innerHTML = '';
    return;
  }
  if(!name){
    tsRenderState(false, '缺 toolset 名称');
    if(msg) msg.innerHTML = '<span style="color:var(--warn)">'
      + '已填网关地址，但未填 toolset 名称。'
      + '完整路径是 <code>' + escHtml(url) + '/toolset/&lt;名称&gt;/mcp</code>'
      + '</span>';
    if(list) list.innerHTML = '';
    return;
  }

  if(msg && !silent) msg.innerHTML = '<span style="color:var(--warn)">'
    + '\u62c9\u53d6\u4e2d\u2026</span>';

  try{
    var r = await fetch('/admin/toolset');
    var d = await r.json();

    if(!d.ok){
      tsRenderState(false, '拉取失败');
      if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 '
        + escHtml(d.error || '') + '</span>';
      return;
    }
    if(!d.enabled){
      tsRenderState(false, d.note || '未启用');
      if(msg) msg.innerHTML = '<span style="color:var(--fg-dim)">'
        + escHtml(d.note || '') + '</span>';
      return;
    }

    tsRenderState(true, d.count + ' 个工具');
    if(msg) msg.innerHTML = '<span style="color:var(--ok)">\u2713 '
      + '\u62c9\u53d6\u6210\u529f\uff1a' + d.count + ' \u4e2a\u76ee\u5f55\u9879'
      + (d.cached ? '\uff08\u7f13\u5b58\uff09' : '')
      + '</span>';

    // 吸收进本地执行表
    var absorbed = 0, known = 0;
    (d.tools || []).forEach(function(t){
      if(CHAT_EXEC[t.name]){ known++; return; }
      if(absorbTool(t)) absorbed++;
    });

    if(list){
      var html = '';
      (d.tools || []).slice(0, 60).forEach(function(t){
        var local = !!CHAT_EXEC[t.name];
        html += '<div style="margin:2px 0">'
          + '<span style="color:' + (local ? 'var(--ok)' : 'var(--fg-dark)') + '">'
          + (local ? '\u2713' : '\u25cb') + '</span> '
          + escHtml(t.name)
          + ' <span style="color:var(--fg-dim)">'
          + escHtml((t.description || '').slice(0, 50)) + '</span></div>';
      });
      if((d.tools || []).length > 60){
        html += '<div style="color:var(--fg-dim);margin-top:4px">'
          + '\u2026\u5171 ' + d.tools.length + ' \u4e2a</div>';
      }
      html += '<div style="margin-top:8px;color:var(--fg-mute)">'
        + '\u672c\u5730\u5df2\u5b9e\u73b0 ' + known + ' \u4e2a\uff0c'
        + '\u65b0\u5438\u6536 ' + absorbed + ' \u4e2a\uff0c'
        + '\u5176\u4f59\u9700\u5176\u4ed6 agent \u6267\u884c</div>';
      list.innerHTML = html;
    }
  }catch(e){
    tsRenderState(false, '异常');
    if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 '
      + escHtml(e.message) + '</span>';
  }
}

async function tsClear(){
  var msg = $('ts_msg');
  try{
    await fetch('/admin/toolset', {cache:'no-store'});
    if(msg) msg.innerHTML = '<span style="color:var(--fg-dim)">'
      + '\u5df2\u91cd\u65b0\u62c9\u53d6\uff08\u7f13\u5b58\u6709\u6548\u671f'
      + '\u5185\u4e0d\u4f1a\u91cd\u590d\u8bf7\u6c42\uff09</span>';
    tsTest(true);
  }catch(e){}
}





// ══════════ 本地模型（VM 内 ONNX 评分）══════════
// 为什么要有这个：用户明确要求「不用工作模型评分，成本太高；
// 用本地小模型」。模型在 VM 内跑，零 API 成本、不联网。

async function localModelProbe(){
  var msg = $('s_lm_msg');
  var st = $('s_lm_state');
  if(msg) msg.innerHTML = '<span style="color:var(--warn)">\u68c0\u6d4b\u4e2d\u2026</span>';
  try{
    var d = await (await fetch('/admin/scoring/local/status')).json();
    var ok = d.vmRunning && d.modelExists;
    var txt = '';
    if(!d.vmRunning) txt = '\u2717 VM \u672a\u8fd0\u884c';
    else if(!d.modelExists) txt = '\u2717 \u6a21\u578b\u6587\u4ef6\u4e0d\u5b58\u5728';
    else if(d.workerAlive) txt = '\u2713 \u5c31\u7eea\uff08PID ' + d.pid + '\uff09';
    else txt = '\u26a0 \u6a21\u578b\u5df2\u5728\uff0c\u670d\u52a1\u672a\u542f\u52a8';
    if(st){
      st.innerHTML = txt;
      st.style.color = ok ? 'var(--ok)' : 'var(--err)';
    }
    if(msg){
      msg.innerHTML = '<span style="color:var(--fg-mute)">\u6a21\u578b: '
        + escHtml(d.model || '-') + '</span>';
    }
  }catch(e){
    if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 ' + escHtml(e.message) + '</span>';
  }
}

async function localModelStart(){
  var msg = $('s_lm_msg');
  if(msg) msg.innerHTML = '<span style="color:var(--warn)">\u52a0\u8f7d\u6a21\u578b\u4e2d\uff08\u7ea6 40 \u79d2\uff09\u2026</span>';
  try{
    var d = await (await fetch('/admin/scoring/local/start', {method:'POST'})).json();
    if(d.ok){
      if(msg) msg.innerHTML = '<span style="color:var(--ok)">\u2713 '
        + escHtml(d.note || '\u5df2\u5c31\u7eea') + '</span>';
    }else{
      if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 '
        + escHtml(d.note || d.error || '\u542f\u52a8\u5931\u8d25') + '</span>';
    }
  }catch(e){
    if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 ' + escHtml(e.message) + '</span>';
  }
  localModelProbe();
}


// ══════════ 探测可用模型 ══════════
// 模型名绝不硬编码：从当前配置的网关 /v1/models 拉真实清单，
// 用户从下拉里选。这样换网关、模型下线都不会导致静默失败。
async function probeModels(role){
  var idMap = {
    working: {input:'w_model', list:'w_model_list', hint:'w_model_hint',
              urlId:'w_url', skId:'w_sk'},
    scoring: {input:'s_model', list:'s_model_list', hint:'s_model_hint',
              urlId:'s_url', skId:'s_sk'}
  };
  var m = idMap[role];
  if(!m) return;

  var hint = $(m.hint);
  var listEl = $(m.list);
  if(hint) hint.innerHTML = '<span style="color:var(--warn)">\u63a2\u6d4b\u4e2d\u2026</span>';

  // 用面板上当前填的 url/sk（可能还没保存），没有就让后端用已保存的
  var url = ($(m.urlId) && $(m.urlId).value) ? $(m.urlId).value.trim() : '';
  var sk = ($(m.skId) && $(m.skId).value) ? $(m.skId).value.trim() : '';

  try{
    var r = await fetch('/admin/models/probe', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({role: role, url: url, sk: sk})
    });
    var d = await r.json();

    if(!d.ok){
      if(hint) hint.innerHTML = '<span style="color:var(--err)">\u2717 '
        + escHtml(d.error || '\u63a2\u6d4b\u5931\u8d25') + '</span>';
      return;
    }

    var models = d.models || [];
    if(!models.length){
      if(hint) hint.innerHTML = '<span style="color:var(--warn)">'
        + '\u7f51\u5173\u672a\u8fd4\u56de\u4efb\u4f55\u6a21\u578b</span>';
      return;
    }

    // 填充 datalist
    if(listEl){
      listEl.innerHTML = models.map(function(x){
        return '<option value="' + escHtml(x.id) + '">'
             + escHtml(x.ownedBy || '') + '</option>';
      }).join('');
    }

    // 提示
    var cur = d.current || '';
    var inList = d.currentAvailable;
    var msg = '\u2713 \u7f51\u5173\u5171 ' + models.length + ' \u4e2a\u6a21\u578b\uff0c'
            + '\u70b9\u8f93\u5165\u6846\u4ece\u4e0b\u62c9\u9009\u62e9';
    if(cur && !inList){
      msg += '<br><span style="color:var(--err)">\u26a0 '
           + '\u5f53\u524d\u914d\u7f6e\u7684\u300c' + escHtml(cur)
           + '\u300d\u4e0d\u5728\u7f51\u5173\u5217\u8868\u91cc\uff0c'
           + '\u8bf7\u91cd\u65b0\u9009\u4e00\u4e2a</span>';
    }
    if(hint) hint.innerHTML = '<span style="color:var(--ok)">' + msg + '</span>';

    // 首次探测且输入框为空 → 自动填第一个（省得用户再点）
    var inp = $(m.input);
    if(inp && !inp.value && models.length === 1){
      inp.value = models[0].id;
    }
  }catch(e){
    if(hint) hint.innerHTML = '<span style="color:var(--err)">\u2717 '
      + escHtml(e.message) + '</span>';
  }
}


// ══════════ 自我进化审查 ══════════
// 目标读者是「人」：不出现 gitSha / worktree / prerestart 等术语，
// 全部翻译成「跑的是新代码吗」「副本能访问吗」「六类测试过没过」。

var SE = {data: null, busy: false};

async function seLoad(){
  var box = $('seList');
  var ov = $('seOverview');
  if(!box) return;
  box.innerHTML = '<div style="color:var(--fg-dim);font-size:12px">'
    + '\u6b63\u5728\u52a0\u8f7d\u2026</div>';

  try{
    var r = await fetch('/admin/selfevo');
    var d = await r.json();
    SE.data = d;
    if(!d.ok){
      box.innerHTML = '<div style="color:var(--err);font-size:12px">\u2717 '
        + escHtml((d.error||{}).message || '\u52a0\u8f7d\u5931\u8d25') + '</div>';
      return;
    }
    seRenderOverview(d);
    seRenderOrphans(d);
    seRenderList(d);
    // 侧边栏计数：待审数量
    var cnt = $('seCnt');
    if(cnt){
      var n = d.readyCount || 0;
      cnt.textContent = n;
      cnt.style.display = n > 0 ? 'inline-block' : 'none';
    }
  }catch(e){
    box.innerHTML = '<div style="color:var(--err);font-size:12px">\u2717 '
      + escHtml(e.message) + '</div>';
  }
}

function seRenderOrphans(d){
  var box = $('seOverview');
  if(!box) return;
  var orphans = d.orphans || [];
  if(!orphans.length) return;

  var h = '<div style="margin-top:10px;padding:10px 12px;border-radius:6px;'
    + 'background:var(--err)18;border-left:3px solid var(--err)">'
    + '<div style="font-size:12px;font-weight:600;color:var(--err)">'
    + '\u26a0 \u53d1\u73b0 ' + orphans.length
    + ' \u4e2a\u6b8b\u7f3a\u7684\u526f\u672c\u5b9e\u4f8b</div>'
    + '<div style="font-size:11px;color:var(--fg-mute);margin:6px 0">'
    + '\u8fd9\u4e9b\u8fdb\u7a0b\u8fd8\u5728\u8fd0\u884c\uff0c'
    + '\u4f46\u5b83\u4eec\u7684\u4ee3\u7801\u76ee\u5f55\u5df2\u6b8b\u7f3a\uff0c'
    + '\u4f1a\u5bfc\u81f4\u9762\u677f\u6253\u5f00\u4f46\u6837\u5f0f\u811a\u672c\u5168 404\u3002</div>';

  orphans.forEach(function(o){
    h += '<div style="font-size:11px;margin:4px 0 4px 8px;color:var(--fg-dim)">'
      + '\u7aef\u53e3 ' + (o.port || '?') + ' \u00b7 PID ' + o.pid
      + ' \u00b7 ' + (o.issues || []).join('\u3001') + '</div>';
  });

  h += '<div style="margin-top:8px">'
    + '<button type="button" class="env-btn" style="padding:4px 12px;'
    + 'font-size:11px" onclick="sePurgeOrphans()">'
    + '\u6e05\u7406\u5168\u90e8\u6b8b\u7f3a\u5b9e\u4f8b</button></div>';
  h += '</div>';

  box.insertAdjacentHTML('beforeend', h);
}

async function sePurgeOrphans(){
  if(!confirm('\u786e\u5b9a\u8981\u6e05\u7406\u6240\u6709\u6b8b\u7f3a\u7684\u526f\u672c\u5b9e\u4f8b\u5417\uff1f'
              + '\n\u8fd9\u4e9a\u4e0d\u4f1a\u5f71\u54cd\u4e3b\u670d\u52a1\u3002')) return;
  var d = await seAction({action:'purge'});
  if(d && d.ok){
    alert('\u5df2\u6e05\u7406 ' + (d.count || 0) + ' \u4e2a');
  }else{
    alert('\u6e05\u7406\u5931\u8d25\uff1a' + ((d && d.error) || '\u672a\u77e5'));
  }
  seLoad();
}

function seRenderOverview(d){
  var ov = $('seOverview');
  if(!ov) return;
  var ready = d.readyCount || 0;
  var waiting = d.waitingCount || 0;

  var color = ready > 0 ? 'var(--ok)' : (waiting > 0 ? 'var(--warn)' : 'var(--fg-dim)');
  var head = ready > 0
    ? ready + ' \u4e2a\u53d8\u66f4\u7b49\u4f60\u5ba1\u67e5'
    : (waiting > 0 ? waiting + ' \u4e2a\u53d8\u66f4\u8fd8\u5728\u9a8c\u8bc1\u4e2d'
                   : '\u76ee\u524d\u6ca1\u6709\u5f85\u5ba1\u53d8\u66f4');

  var html = '<div style="padding:12px 14px;border-radius:6px;'
    + 'background:var(--panel-2);border-left:3px solid ' + color + '">'
    + '<div style="font-size:13px;font-weight:600;color:' + color + '">'
    + escHtml(head) + '</div>'
    + '<div style="font-size:11px;color:var(--fg-dim);margin-top:6px">'
    + '\u4e3b\u670d\u52a1\u59cb\u7ec8\u5728\u8fd0\u884c\uff0c\u53ef\u968f\u65f6\u5bf9\u6bd4\uff1a'
    + '<a href="' + d.mainUrl + '" target="_blank" style="color:var(--accent)">'
    + '\u6253\u5f00\u4e3b\u670d\u52a1\u9762\u677f</a>'
    + '</div></div>';

  ov.innerHTML = html;
}

function seRenderList(d){
  var box = $('seList');
  if(!box) return;
  var cands = d.candidates || [];
  if(!cands.length){
    box.innerHTML = '<div style="padding:24px;text-align:center;'
      + 'color:var(--fg-dim);font-size:12px">'
      + 'AI \u8fd8\u6ca1\u6709\u63d0\u4ea4\u4efb\u4f55\u53d8\u66f4\u3002'
      + '<br>\u5f53\u5b83\u6539\u4e86\u4ee3\u7801\u5e76\u901a\u8fc7\u9a8c\u8bc1\uff0c'
      + '\u4f1a\u51fa\u73b0\u5728\u8fd9\u91cc\u3002</div>';
    return;
  }

  var html = '';
  cands.forEach(function(c, i){
    html += seRenderCard(c, i);
  });
  box.innerHTML = html;
}

function seRenderCard(c, i){
  var rf = c.readyForReview || {};
  var ready = rf.ready;
  var decision = (c.state || {}).decision || '';

  var stripColor = ready ? 'var(--ok)'
    : (rf.blockers && rf.blockers.length ? 'var(--warn)' : 'var(--fg-dim)');

  var h = '<div style="margin-bottom:14px;border:1px solid var(--border);'
    + 'border-radius:6px;overflow:hidden">';

  // ── 标题栏 ──
  h += '<div style="padding:12px 14px;background:var(--panel-2);'
    + 'border-left:3px solid ' + stripColor + '">'
    + '<div style="display:flex;justify-content:space-between;'
    + 'align-items:flex-start;gap:12px">'
    + '<div style="flex:1">'
    + '<div style="font-size:14px;font-weight:600">'
    + escHtml(c.title || c.branch) + '</div>'
    + '<div style="font-size:11px;color:var(--fg-dim);margin-top:4px">'
    + escHtml(c.diffSummary || '') + '</div>'
    + '</div>'
    + '<div style="text-align:right;white-space:nowrap">';

  if(decision === 'approved'){
    h += '<span style="font-size:11px;color:var(--ok)">\u2713 \u4f60\u5df2\u6279\u51c6</span>';
  }else if(decision === 'rejected'){
    h += '<span style="font-size:11px;color:var(--err)">\u2717 \u4f60\u5df2\u9a73\u56de</span>';
  }else if(decision === 'changes'){
    h += '<span style="font-size:11px;color:var(--warn)">\u21ba \u5df2\u8981\u6c42\u4fee\u6539</span>';
  }else if(ready){
    h += '<span style="font-size:11px;color:var(--ok)">\u2713 \u53ef\u4ee5\u5ba1\u4e86</span>';
  }else{
    h += '<span style="font-size:11px;color:var(--warn)">\u23f3 \u9a8c\u8bc1\u4e2d</span>';
  }
  h += '</div></div></div>';

  // ── 正文 ──
  h += '<div style="padding:12px 14px">';

  // 1. 六类测试
  var t = (c.reports || {}).tests;
  h += '<div style="margin-bottom:12px">'
    + '<div style="font-size:12px;font-weight:600;margin-bottom:6px">'
    + '\u5b83\u6539\u5b8c\u540e\u81ea\u5df1\u6d4b\u4e86\u4ec0\u4e48</div>';
  if(!t){
    h += '<div style="font-size:11px;color:var(--fg-dim)">'
      + '\u8fd8\u6ca1\u6d4b</div>';
  }else{
    (t.results || []).forEach(function(r){
      var mark = r.skipped ? '\u2014'
        : (r.ok ? '<span style="color:var(--ok)">\u2713</span>'
                : '<span style="color:var(--err)">\u2717</span>');
      var note = r.skipped ? ' <span style="color:var(--fg-dim)">'
        + '\uff08\u672c\u9879\u65e0\u9700\uff09</span>'
        : (r.error ? ' <span style="color:var(--err)">'
            + escHtml(String(r.error).slice(0, 60)) + '</span>' : '');
      h += '<div style="font-size:11px;margin:2px 0 2px 8px">'
        + mark + ' ' + escHtml(r.label) + note + '</div>';
    });
  }
  h += '</div>';

  // 2. 副本启动验证
  var p = (c.reports || {}).prerestart;
  h += '<div style="margin-bottom:12px">'
    + '<div style="font-size:12px;font-weight:600;margin-bottom:6px">'
    + '\u65b0\u4ee3\u7801\u80fd\u4e0d\u80fd\u771f\u8dd1\u8d77\u6765</div>';
  if(!p){
    h += '<div style="font-size:11px;color:var(--fg-dim)">'
      + '\u8fd8\u6ca1\u9a8c\u8bc1</div>';
  }else{
    (p.checks || []).forEach(function(ch){
      var mark = ch.ok ? '<span style="color:var(--ok)">\u2713</span>'
                       : '<span style="color:var(--err)">\u2717</span>';
      h += '<div style="font-size:11px;margin:2px 0 2px 8px">'
        + mark + ' ' + escHtml(ch.label);
      if(ch.note){
        h += ' <span style="color:var(--fg-dim)">'
          + escHtml(ch.note) + '</span>';
      }
      h += '</div>';
    });
  }
  h += '</div>';

  // 3. 阻断项与提醒
  if((rf.blockers || []).length){
    h += '<div style="margin-bottom:10px;padding:8px 10px;border-radius:4px;'
      + 'background:var(--warn)18;border-left:2px solid var(--warn)">';
    rf.blockers.forEach(function(b){
      h += '<div style="font-size:11px;color:var(--warn)">'
        + '\u2717 ' + escHtml(b) + '</div>';
    });
    h += '</div>';
  }
  if((rf.warnings || []).length){
    h += '<div style="margin-bottom:10px;padding:8px 10px;border-radius:4px;'
      + 'background:var(--border-soft)">';
    rf.warnings.forEach(function(w){
      h += '<div style="font-size:11px;color:var(--fg-mute)">'
        + '\u26a0 ' + escHtml(w) + '</div>';
    });
    h += '</div>';
  }

  // 4. 副本服务访问入口
  var inst = c.instance;
  var alive = inst && inst.alive;
  var port = inst ? inst.port : (p ? p.port : null);

  h += '<div style="margin-bottom:10px;padding:10px;border-radius:4px;'
    + 'background:var(--panel-2)">'
    + '<div style="font-size:11px;color:var(--fg-mute);margin-bottom:6px">'
    + '\u4f60\u53ef\u4ee5\u81ea\u5df1\u4e0a\u624b\u8bd5\u4e00\u8bd5</div>';

  if(alive && inst){
    h += '<div style="font-size:11px;margin-bottom:8px">'
      + '<span style="color:var(--ok)">\u25cf</span> '
      + '\u65b0\u7248\u672c\u6b63\u5728\u8fd0\u884c\uff1a'
      + '<a href="' + inst.reviewUrl + '" target="_blank" '
      + 'style="color:var(--accent)">'
      + '\u6253\u5f00\u65b0\u7248\u9762\u677f</a>'
      + '<span style="color:var(--fg-dim)">\uff08\u7aef\u53e3 '
      + inst.port + '\uff09</span></div>'
      + '<div style="font-size:11px;margin-bottom:8px">'
      + '<span style="color:var(--fg-dim)">\u25cf</span> '
      + '\u65e7\u7248\u672c\u4e5f\u5728\uff0c\u53ef\u5bf9\u6bd4\uff1a'
      + '<a href="' + (inst.mainUrl || '') + '" target="_blank" '
      + 'style="color:var(--accent)">\u6253\u5f00\u65e7\u7248\u9762\u677f</a>'
      + '<span style="color:var(--fg-dim)">\uff08\u7aef\u53e3 '
      + (inst.mainPort || d.mainPort) + '\uff09</span></div>';
  }else{
    h += '<div style="font-size:11px;color:var(--fg-dim);margin-bottom:8px">'
      + '\u526f\u672c\u670d\u52a1\u672a\u8fd0\u884c\u3002'
      + '\u70b9\u4e0b\u9762\u6309\u94ae\u542f\u52a8\u540e\u53ef\u4e0a\u624b\u6d4b\u8bd5\u3002</div>';
  }

  // 按钮行
  h += '<div style="display:flex;gap:8px;flex-wrap:wrap">';
  if(!alive){
    h += '<button type="button" class="env-btn" style="padding:4px 12px;'
      + 'font-size:11px" onclick="seStart(\'' + seJsEsc(c.path) + '\')">'
      + '\u542f\u52a8\u65b0\u7248\u672c\u4f9b\u6211\u6d4b\u8bd5</button>';
  }else{
    h += '<button type="button" class="env-btn" style="padding:4px 12px;'
      + 'font-size:11px;background:#21262d" '
      + 'onclick="seStop(\'' + seJsEsc(c.path) + '\')">'
      + '\u505c\u6389\u65b0\u7248\u672c</button>';
  }
  h += '</div></div>';

  // 5. 审查决定
  h += '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;'
    + 'padding-top:10px;border-top:1px solid var(--border)">'
    + '<span style="font-size:11px;color:var(--fg-mute)">'
    + '\u770b\u5b8c\u4e86\uff0c\u4f60\u7684\u7ed3\u8bba\uff1a</span>'
    + '<button type="button" class="env-btn" style="padding:4px 14px;'
    + 'font-size:11px" onclick="seDecide(\'' + seJsEsc(c.path)
    + '\',\'approved\')">\u540c\u610f\u5408\u5e76</button>'
    + '<button type="button" class="env-btn" style="padding:4px 12px;'
    + 'font-size:11px;background:#21262d" onclick="seDecide(\''
    + seJsEsc(c.path) + '\',\'changes\')">\u8981\u6c42\u4fee\u6539</button>'
    + '<button type="button" class="env-btn" style="padding:4px 12px;'
    + 'font-size:11px;background:#21262d" onclick="seDecide(\''
    + seJsEsc(c.path) + '\',\'rejected\')">\u9a73\u56de</button>'
    + '</div>';

  h += '<div style="font-size:10px;color:var(--fg-dim);margin-top:8px">'
    + '\u6ce8\uff1a\u8fd9\u91cc\u53ea\u8bb0\u5f55\u4f60\u7684\u610f\u89c1\uff0c'
    + '\u4e0d\u4f1a\u81ea\u52a8\u5408\u5e76\u4ee3\u7801\u3002'
    + '\u5408\u5e76\u9700\u5728\u4ed3\u5e93\u91cc\u624b\u52a8\u6267\u884c\u3002'
    + '</div>';

  h += '</div></div>';
  return h;
}

function seJsEsc(s){
  return String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'");
}

async function seAction(body){
  if(SE.busy) return null;
  SE.busy = true;
  try{
    var r = await fetch('/admin/selfevo/action', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    return await r.json();
  }catch(e){
    return {ok:false, error:e.message};
  }finally{
    SE.busy = false;
  }
}

async function seStart(wt){
  var box = $('seList');
  if(box) box.innerHTML = '<div style="padding:20px;text-align:center;'
    + 'color:var(--warn);font-size:12px">'
    + '\u6b63\u5728\u542f\u52a8\u65b0\u7248\u672c\u2026'
    + '\u9700\u8981\u7b49 60 \u79d2\u786e\u8ba4\u5b83\u4e0d\u4f1a\u5d29\uff0c'
    + '\u8bf7\u7a0d\u7b49</div>';
  var d = await seAction({action:'start', worktree: wt});
  if(!d || !d.ok){
    alert('\u542f\u52a8\u5931\u8d25\uff1a' + ((d && d.error) || '\u672a\u77e5\u9519\u8bef'));
  }
  seLoad();
}

async function seStop(wt){
  await seAction({action:'stop', worktree: wt});
  seLoad();
}

async function seDecide(wt, decision){
  var label = {approved:'\u540c\u610f\u5408\u5e76',
               changes:'\u8981\u6c42\u4fee\u6539',
               rejected:'\u9a73\u56de'}[decision] || decision;
  var note = prompt('\u8bf7\u5199\u4e00\u53e5\u7406\u7531\uff08\u53ef\u7559\u7a7a\uff09\uff1a'
                    + '\u4f60\u9009\u4e86\u300c' + label + '\u300d');
  if(note === null) return;
  var d = await seAction({action:decision, worktree: wt, note:note});
  if(!d || !d.ok){
    alert('\u8bb0\u5f55\u5931\u8d25\uff1a' + ((d && d.error) || '\u672a\u77e5\u9519\u8bef'));
  }
  seLoad();
}


// ══════════ 权限模式 ══════════
var PM_DATA = null;

async function loadPermissions(){
  try{
    var r = await fetch('/admin/permissions');
    var d = await r.json();
    if(d.error) return;
    PM_DATA = d;

    var sel = $('pm_mode');
    if(sel) sel.value = d.current || 'normal';

    var ws = $('pm_ws');
    if(ws) ws.textContent = d.workspace || '—';

    var hint = $('pm_hint');
    if(hint){
      if(d.current === 'expert'){
        hint.innerHTML = '<span style="color:var(--warn)">'
          + '\u26a0 \u5168\u7cfb\u7edf\u6743\u9650\uff0c'
          + '\u53ef\u8bfb\u5199\u4efb\u610f\u8def\u5f84</span>';
      } else {
        hint.innerHTML = '<span style="color:var(--ok)">'
          + '\u2713 \u9650\u5de5\u4f5c\u533a\uff0c'
          + '\u5b89\u5168\u9ed8\u8ba4</span>';
      }
    }

    renderMatrix(d);
  }catch(e){}
}

function renderMatrix(d){
  var box = $('pm_matrix');
  if(!box) return;

  var cur = d.current;
  var items = [
    ['read_workspace', '\u8bfb\u5de5\u4f5c\u533a'],
    ['write_workspace', '\u5199\u5de5\u4f5c\u533a'],
    ['read_system', '\u8bfb\u7cfb\u7edf\u4efb\u610f\u8def\u5f84'],
    ['write_system', '\u5199\u7cfb\u7edf\u4efb\u610f\u8def\u5f84'],
    ['delete', '\u5220\u9664\u6587\u4ef6'],
    ['exec_ws', '\u5de5\u4f5c\u533a\u5185\u6267\u884c\u547d\u4ee4'],
    ['exec_any', '\u4efb\u610f\u76ee\u5f55\u6267\u884c'],
    ['install', '\u5b89\u88c5\u4f9d\u8d56'],
    ['network', '\u8054\u7f51']
  ];

  function val(cfg, key){
    var a = cfg.allowed || {};
    var m = {
      read_workspace: true,
      write_workspace: true,
      read_system: a.readSystem,
      write_system: a.writeSystem,
      delete: a.delete,
      exec_ws: a.execInWorkspace,
      exec_any: a.execAnywhere,
      install: a.installPackages,
      network: a.network
    };
    return !!m[key];
  }

  var html = '<table style="width:100%;font-size:11px;'
    + 'border-collapse:collapse">';
  html += '<tr style="color:var(--fg-dim)">'
    + '<td style="padding:5px 8px;border-bottom:1px solid var(--border-soft);'
    + 'width:44%">\u80fd\u529b</td>'
    + '<td style="padding:5px 8px;border-bottom:1px solid var(--border-soft);'
    + 'text-align:center">\u666e\u901a\u6a21\u5f0f'
    + (cur === 'normal' ? ' <span style="color:var(--ok)">\u25c0</span>' : '')
    + '</td>'
    + '<td style="padding:5px 8px;border-bottom:1px solid var(--border-soft);'
    + 'text-align:center">\u4e13\u5bb6\u6a21\u5f0f'
    + (cur === 'expert' ? ' <span style="color:var(--ok)">\u25c0</span>' : '')
    + '</td></tr>';

  items.forEach(function(it){
    var k = it[0], label = it[1];
    var n = val(d.normal, k);
    var e = val(d.expert, k);
    var hl = cur === 'normal';
    function cell(on, isCur){
      var c = on ? 'var(--ok)' : 'var(--fg-dark)';
      var t = on ? '\u2713' : '\u2014';
      var bg = (isCur ? 'background:var(--border-soft);' : '');
      return '<td style="padding:5px 8px;text-align:center;' + bg
        + 'color:' + c + ';font-size:13px">' + t + '</td>';
    }
    html += '<tr>'
      + '<td style="padding:5px 8px;color:var(--fg-mute)">' + label + '</td>'
      + cell(n, cur === 'normal')
      + cell(e, cur === 'expert')
      + '</tr>';
  });
  html += '</table>';
  box.innerHTML = html;
}

async function onPermissionModeChange(){
  var v = $('pm_mode').value;
  if(v === 'expert'){
    if(!confirm('\u5207\u6362\u5230\u4e13\u5bb6\u6a21\u5f0f\uff1f\n\n'
      + '\u5de5\u5177\u5c06\u83b7\u5f97\u5168\u7cfb\u7edf\u8bfb\u5199\u3001'
      + '\u5220\u9664\u3001\u5b89\u88c5\u4f9d\u8d56\u7684\u80fd\u529b\u3002\n'
      + '\u7cfb\u7edf\u5173\u952e\u8def\u5f84\u4e0e\u9ad8\u5371\u547d\u4ee4'
      + '\u4ecd\u4f1a\u62e6\u622a\u3002\n\n\u786e\u5b9a\uff1f')) {
      $('pm_mode').value = 'normal';
      return;
    }
  }
  try{
    var r = await fetch('/admin/config', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({governance:{permissionMode:v}})
    });
    var d = await r.json();
    if(d.ok){ await loadPermissions(); }
  }catch(e){}
}


// ══════════ VM 一键安装 ══════════
function vmRenderSteps(steps){
  var box = $('vmSteps');
  if(!box) return;
  if(!steps || !steps.length){ box.style.display='none'; return; }
  var label = {
    rootfs:  '\u2460 \u4e0b\u8f7d rootfs',
    machine: '\u2461 \u521b\u5efa\u5e76\u542f\u52a8\u865a\u62df\u673a',
    jupyter: '\u2462 \u5b89\u88c5\u5e76\u542f\u52a8 JupyterLab'
  };
  var html = '';
  steps.forEach(function(s){
    var icon = s.ok ? '\u2713' : '\u2717';
    var col  = s.ok ? 'var(--ok)' : 'var(--err)';
    var ms   = s.ms ? ' (' + (s.ms/1000).toFixed(1) + 's)' : '';
    html += '<div style="margin:3px 0"><span style="color:' + col + '">'
          + icon + '</span> ' + (label[s.step] || s.step) + ms
          + (s.note ? ' <span style="color:var(--fg-dim)">'
              + escHtml(s.note.slice(0, 80)) + '</span>' : '')
          + '</div>';
  });
  box.innerHTML = html;
  box.style.display = 'block';
}

async function vmBootstrap(){
  var btn = $('vmSetupBtn');
  var msg = $('rt_vmMsg');
  var steps = $('vmSteps');
  if(btn){ btn.disabled = true; btn.textContent = '\u5b89\u88c5\u4e2d\u2026'; }
  if(msg) msg.innerHTML = '<span style="color:var(--warn)">'
    + '\u6b63\u5728\u5b89\u88c5\uff0c\u9996\u6b21\u7ea6 2 \u5206\u949f\uff0c'
    + '\u8bf7\u52ff\u5173\u95ed\u9875\u9762\u2026</span>';
  if(steps) steps.style.display = 'none';

  var t0 = Date.now();
  try{
    var r = await fetch('/admin/runtime/action', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({action:'bootstrap'})
    });
    var d = await r.json();
    var el = ((Date.now()-t0)/1000).toFixed(0);

    vmRenderSteps(d.steps || []);

    if(d.ok){
      if(msg) msg.innerHTML = '<span style="color:var(--ok)">'
        + '\u2713 \u5b89\u88c5\u5b8c\u6210\uff08' + el + 's\uff09'
        + (d.url ? '\u3000<a href="' + d.url
            + '" target="_blank" style="color:var(--accent)">'
            + '\u6253\u5f00 JupyterLab</a>' : '')
        + '</span>';
      setTimeout(loadRuntime, 600);
    }else{
      if(msg) msg.innerHTML = '<span style="color:var(--err)">'
        + '\u2717 \u5931\u8d25\uff1a' + escHtml(d.error || d.message || '')
        + '</span>';
    }
  }catch(e){
    if(msg) msg.innerHTML = '<span style="color:var(--err)">'
      + '\u2717 ' + escHtml(e.message) + '</span>';
  }finally{
    if(btn){ btn.disabled = false; btn.textContent = '\u4e00\u952e\u5b89\u88c5\u5e76\u542f\u52a8'; }
  }
}

async function vmJupyter(){
  if(!RT_CACHE || !RT_CACHE.vm || !RT_CACHE.vm.jupyterReady){
    // 未就绪 → 自动装上
    var msg = $('rt_vmMsg');
    if(msg) msg.innerHTML = '<span style="color:var(--warn)">'
      + 'JupyterLab \u672a\u5c31\u7eea\uff0c\u6b63\u5728\u542f\u52a8\u2026</span>';
    try{
      var r = await fetch('/admin/runtime/action', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({action:'jupyter', sub:'start'})
      });
      var d = await r.json();
      if(d.ok && d.vm && d.vm.jupyterUrl){
        window.open(d.vm.jupyterUrl, '_blank');
        if(msg) msg.innerHTML = '<span style="color:var(--ok)">\u2713 \u5df2\u6253\u5f00</span>';
        setTimeout(loadRuntime, 600);
      }else{
        if(msg) msg.innerHTML = '<span style="color:var(--err)">'
          + '\u2717 \u542f\u52a8\u5931\u8d25\uff0c\u8bf7\u5148\u70b9\u300c'
          + '\u4e00\u952e\u5b89\u88c5\u5e76\u542f\u52a8\u300d</span>';
      }
    }catch(e){
      if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 ' + escHtml(e.message) + '</span>';
    }
    return;
  }
  window.open(RT_CACHE.vm.jupyterUrl, '_blank');
}

// ══════════ 运行环境 ══════════
var RT_CACHE = null;

async function loadRuntime(){
  try{
    var r = await fetch('/admin/runtime');
    var d = await r.json();
    if(d.error){ return; }
    RT_CACHE = d;
    renderRuntime(d);
  }catch(e){
    var el = $('rt_current');
    if(el) el.textContent = '探测失败: ' + e.message;
  }
}

function renderRuntime(d){
  var cap = d.cap || {};
  var cur = d.current || 'native';
  var rec = d.recommend || 'native';

  // 模式下拉
  var sel = $('rt_mode');
  if(sel){
    var cfgMode = window.__rtCfgMode || 'auto';
    sel.value = cfgMode;
  }

  // 当前生效
  var ce = $('rt_current');
  if(ce){
    var txt = cur === 'vm' ? '\u865a\u62df\u673a\u6a21\u5f0f'
                           : '\u672c\u673a\u6a21\u5f0f';
    var color = cur === 'vm' ? 'var(--ok)' : 'var(--accent)';
    ce.innerHTML = '<b style="color:' + color + '">' + txt + '</b>'
      + ' \u00b7 \u6267\u884c\u540e\u7aef ' + (d.executor ?
        d.executor.backend : '?');
  }

  // 提示
  var mh = $('rt_modeHint');
  if(mh){
    if(rec === cur){
      mh.innerHTML = '<span style="color:var(--ok)">\u2713 ' ;
      mh.textContent = '\u27a4 ' + (d.reason || '');
    } else {
      mh.textContent = '\u63a8\u8350 ' + rec + '\uff1a' + (d.reason || '');
    }
  }

  // 能力分工
  var box = $('rt_caps');
  if(box && d.caps){
    var rows = [];
    var label = {
      httpService: 'HTTP \u670d\u52a1',
      promptGovernance: '\u63d0\u793a\u8bcd\u6cbb\u7406',
      ragStorage: 'RAG \u5b58\u50a8',
      vectorInference: '\u5411\u91cf\u63a8\u7406',
      codeExec: '\u4ee3\u7801\u6267\u884c',
      docker: 'Docker',
      jupyter: 'JupyterLab',
      batchFiles: '\u6279\u91cf\u6587\u4ef6'
    };
    var html = '<table style="width:100%;font-size:11px;'
      + 'border-collapse:collapse">';
    html += '<tr style="color:var(--fg-dim)">'
      + '<td style="padding:4px 6px;border-bottom:1px solid var(--border-soft)">'
      + '\u4efb\u52a1</td>'
      + '<td style="padding:4px 6px;border-bottom:1px solid var(--border-soft)">'
      + '\u4f4d\u7f6e</td>'
      + '<td style="padding:4px 6px;border-bottom:1px solid var(--border-soft)">'
      + '\u7406\u7531</td></tr>';
    Object.keys(d.caps).forEach(function(k){
      var v = d.caps[k];
      var where = v.where;
      var col = where === 'vm' ? 'var(--ok)'
              : (where === 'unavailable' ? 'var(--fg-dark)' : 'var(--accent)');
      var wtext = where === 'vm' ? '\u865a\u62df\u673a'
                : (where === 'unavailable' ? '\u4e0d\u53ef\u7528' : '\u672c\u673a');
      html += '<tr>';
      html += '<td style="padding:4px 6px;color:var(--fg-mute)">'
            + (label[k] || k) + '</td>';
      html += '<td style="padding:4px 6px;color:' + col + '">' + wtext + '</td>';
      html += '<td style="padding:4px 6px;color:var(--fg-dim)">'
            + (v.reason || '') + '</td>';
      html += '</tr>';
    });
    html += '</table>';
    box.innerHTML = html;
  }

  // VM 状态
  var vs = $('rt_vmState');
  if(vs){
    if(!cap.vmDeployed){
      vs.innerHTML = '<span style="color:var(--fg-dark)">QEMU \u672a\u90e8\u7f72</span>';
    } else if(!cap.vmDiskExists){
      vs.innerHTML = '<span style="color:var(--warn)">\u78c1\u76d8\u672a\u521b\u5efa</span>';
    } else if(cap.vmRunning){
      vs.innerHTML = '<span style="color:var(--ok)">\u2713 \u8fd0\u884c\u4e2d (PID '
        + cap.vmPids.join(',') + ')</span>';
    } else {
      vs.innerHTML = '<span style="color:var(--fg-mute)">\u5df2\u5b89\u88c5\uff0c\u672a\u542f\u52a8</span>';
    }
  }

  var vi = $('rt_vmInfo');
  if(vi){
    var lines = [];
    lines.push('<span style="color:var(--fg-dim)">QEMU    </span>'
      + (cap.vmDeployed ? '\u2713 \u5df2\u90e8\u7f72' : '\u2717 \u672a\u90e8\u7f72'));
    lines.push('<span style="color:var(--fg-dim)">WHPX    </span>'
      + (cap.whpx ? '\u2713 \u53ef\u7528\uff08\u786c\u4ef6\u52a0\u901f\uff09'
                  : '\u2717 ' + (cap.whpxNote || '\u4e0d\u53ef\u7528')));
    if(cap.vmDiskExists){
      lines.push('<span style="color:var(--fg-dim)">\u78c1\u76d8    </span>'
        + cap.vmDiskSizeGB + ' GB');
    }
    if(cap.ports){
  
    }
    vi.innerHTML = lines.join('<br>');
  }
}

async function onRuntimeModeChange(){
  var v = $('rt_mode').value;
  window.__rtCfgMode = v;
  // 保存到后端配置
  try{
    await fetch('/admin/config', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({governance:{runtimeMode:v}})
    });
    await loadRuntime();
  }catch(e){}
}

async function vmAction(act){
  var msg = $('rt_vmMsg');
  if(msg) msg.innerHTML = '<span style="color:var(--warn)">'
    + act + ' \u4e2d\uff0c\u8bf7\u7a0d\u5019\u2026</span>';
  try{
    var r = await fetch('/admin/runtime/action', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({action:act})
    });
    var d = await r.json();
    if(d.error){
      if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 '
        + (d.error.message || '') + '</span>';
      return;
    }
    if(msg) msg.innerHTML = '<pre style="margin:0;font-size:10px;'
      + 'color:var(--fg-mute);white-space:pre-wrap;max-height:120px;'
      + 'overflow:auto">' + (d.output || d.message || '') + '</pre>';
    setTimeout(loadRuntime, 800);
  }catch(e){
    if(msg) msg.innerHTML = '<span style="color:var(--err)">\u2717 '
      + e.message + '</span>';
  }
}

function openJupyter(){
  if(!RT_CACHE || !RT_CACHE.cap || !RT_CACHE.cap.jupyterReady){
    alert('JupyterLab \u672a\u5c31\u7eea\u3002\u8bf7\u5148\u542f\u52a8 VM '
      + '\u5e76\u786e\u8ba4 provision.sh \u5df2\u6267\u884c\u3002');
    return;
  }
  var p = RT_CACHE.cap.ports.jupyter;
  window.open('http://127.0.0.1:' + p + '/lab?token=glassbox', '_blank');
}

// ══════════ 侧边栏展开/收起 ══════════
function applySideBar(mode){
  var mini = (mode === 'mini');
  document.documentElement.setAttribute('data-side', mini ? 'mini' : 'wide');
  var btn = document.getElementById('sideToggle');
  if(btn){
    btn.textContent = mini ? '\u00bb' : '\u00ab';
    btn.title = mini ? '展开菜单 (Ctrl+B)' : '收起菜单 (Ctrl+B)';
  }
  try{ localStorage.setItem('glassbox-side', mini ? 'mini' : 'wide'); }catch(e){}
}

function toggleSideBar(){
  var cur = document.documentElement.getAttribute('data-side');
  applySideBar(cur === 'mini' ? 'wide' : 'mini');
}

(function initSideBar(){
  var saved = null;
  try{ saved = localStorage.getItem('glassbox-side'); }catch(e){}
  // 窄屏默认收起
  if(!saved && window.innerWidth < 960) saved = 'mini';
  applySideBar(saved || 'wide');

  // Ctrl+B 快捷键
  document.addEventListener('keydown', function(ev){
    if((ev.ctrlKey || ev.metaKey) && (ev.key === 'b' || ev.key === 'B')){
      ev.preventDefault();
      toggleSideBar();
    }
  });
})();


// ══════════ 主题切换 ══════════
function applyTheme(t){
  var light = (t === 'light');
  document.documentElement.setAttribute('data-theme', light ? 'light' : 'dark');
  var btn = document.getElementById('themeToggle');
  if(btn) btn.textContent = light ? '\u263e \u6df1\u8272' : '\u2600 \u6d45\u8272';
  try{ localStorage.setItem('glassbox-theme', light ? 'light' : 'dark'); }catch(e){}
}

function toggleTheme(){
  var cur = document.documentElement.getAttribute('data-theme');
  applyTheme(cur === 'light' ? 'dark' : 'light');
}

(function initTheme(){
  var saved = null;
  try{ saved = localStorage.getItem('glassbox-theme'); }catch(e){}
  if(!saved){
    // 跟随系统
    var mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)');
    saved = (mq && mq.matches) ? 'light' : 'dark';
  }
  applyTheme(saved);
})();

function $(id){return document.getElementById(id)}
// ══ RAG 数据浏览与打分 ══
let RAG_OFFSET = 0;
const RAG_LIMIT = 30;

async function loadRag(offset){
  if(offset !== undefined) RAG_OFFSET = offset;

  const sid = $('rfSession') ? $('rfSession').value : '';
  const kind = $('rfKind') ? $('rfKind').value : '';
  const scored = $('rfScored') ? $('rfScored').value : '';
  const order = $('rfOrder') ? $('rfOrder').value : 'seq';
  const q = $('rfQ') ? $('rfQ').value.trim() : '';

  const p = new URLSearchParams();
  if(sid) p.set('session', sid);
  if(kind) p.set('kind', kind);
  if(scored === '1') p.set('scored', '1');
  if(scored === '0') p.set('scored', '0');
  if(q) p.set('q', q);
  p.set('order', order);
  p.set('limit', RAG_LIMIT);
  p.set('offset', RAG_OFFSET);

  try{
    const r = await fetch('/admin/rag/records?' + p.toString());
    const d = await r.json();
    renderRagStats(d.stats);
    renderRagSessionOptions(d.sessions || []);
    renderRagList(d);
  }catch(e){
    $('ragList').innerHTML = '<div class="hint" style="color:var(--err)">'
      + '加载失败: ' + e.message + '</div>';
  }
}

function renderRagSessionOptions(sessions){
  const sel = $('rfSession');
  if(!sel || sel.dataset.filled === '1') return;
  const cur = sel.value;
  sel.innerHTML = '<option value="">全部会话</option>';
  sessions.forEach(x => {
    const sid = x.id || '';
    const short = sid.replace(/^session-/, '').slice(0, 12);
    const o = document.createElement('option');
    o.value = sid;
    o.textContent = short + ' (' + (x.records||0) + '条)';
    sel.appendChild(o);
  });
  if(cur) sel.value = cur;
  sel.dataset.filled = '1';

  // 同步填充整理范围下拉
  const cl = $('clScope');
  if(cl && cl.dataset.filled !== '1'){
    cl.innerHTML = '<option value="">全部会话</option>';
    sessions.forEach(x => {
      const o = document.createElement('option');
      o.value = x.id;
      o.textContent = shortSid(x.id) + ' (' + (x.records||0) + '条)';
      cl.appendChild(o);
    });
    cl.dataset.filled = '1';
  }
}

function renderRagStats(st){
  if(!st) return;
  const dist = st.dist || {};
  let dh = '';
  Object.entries(dist).forEach(([k,v]) => {
    dh += '<span style="color:var(--fg-mute);font-size:10px;margin-right:8px">'
       +  k + ':' + v + '</span>';
  });

  $('ragStats').innerHTML =
    '<div class="s"><div class="k">总记录</div><div class="v">'
      + fmtNum(st.total) + '</div></div>'
  + '<div class="s"><div class="k">已评分</div><div class="v" '
      + 'style="color:var(--ok)">' + fmtNum(st.scored) + '</div></div>'
  + '<div class="s"><div class="k">未评分</div><div class="v" '
      + 'style="color:var(--warn)">' + fmtNum(st.unscored) + '</div></div>'
  + '<div class="s"><div class="k">进度</div><div class="v">'
      + st.progress + '<span style="font-size:11px">%</span></div></div>'
  + '<div class="s"><div class="k">平均分</div><div class="v">'
      + (st.avgScore !== null ? st.avgScore : '-') + '</div></div>';
}

function renderRagList(d){
  // 注：改为事件委托后不再需要引号拼接变量
  const box = $('ragList');
  const items = d.items || [];

  if(!items.length){
    box.innerHTML = '<div class="hint" style="padding:14px;'
      + 'border:1px dashed var(--border);border-radius:6px">没有匹配的记录</div>';
    $('ragPager').innerHTML = '';
    return;
  }

  let html = '';
  items.forEach((it, i) => {
    const sc = it.score;
    const cls = sc === null || sc === undefined ? ''
              : (sc >= 70 ? ' hi' : ' scored');
    const sid = it.session || '';
    const h = it.hash || '';

    html += '<div class="rec' + cls + '">';
    html += '<div class="rec-head">';
    html += '<span class="rec-kind">' + (it.kind||'?') + '</span>';
    html += '<span>seq=' + (it.seq ?? '-') + '</span>';
    html += '<span>' + fmtNum(it.units) + ' 单位</span>';
    html += '<span style="font-family:ui-monospace;color:var(--fg-dark)">'
         +  h + '</span>';
    html += '</div>';

    // 摘要
    html += '<div class="rec-sum">'
         +  (it.summary || '(无摘要)').replace(/</g,'&lt;') + '</div>';

    // 评分按钮
    html += '<div class="rec-btns">';
    html += '<span style="font-size:11px;color:var(--fg-dim);margin-right:4px">'
         +  '人工评分</span>';
    // 用 data-* 携带参数，事件靠委托（避免引号拼接地狱）
    const dattr = ' data-sid="' + esc(sid) + '" data-hash="' + esc(h) + '"';
    [100, 80, 60, 40, 20, 0].forEach(v => {
      const on = (sc === v) ? ' on' : '';
      html += '<button class="score-btn' + on + '" data-score="' + v + '"'
           +  dattr + '>' + v + '</button>';
    });
    if(sc !== null && sc !== undefined){
      html += '<button class="score-btn clear" data-score="null"'
           +  dattr + '>清除</button>';
      html += '<span class="score-cur">当前 ' + sc + '</span>';
    }
    // 查看原文
    html += '<button class="score-btn view-body" style="margin-left:auto"'
         +  dattr + '>看原文</button>';
    html += '</div>';
    html += '</div>';
  });

  box.innerHTML = html;

  // 分页
  const total = d.total || 0;
  const cur = RAG_OFFSET;
  let pg = '<span style="font-size:12px;color:var(--fg-dim)">共 '
         + fmtNum(total) + ' 条　';
  if(cur > 0){
    pg += '<button class="score-btn" onclick="loadRag('
        + Math.max(0, cur - RAG_LIMIT) + ')">← 上一页</button> ';
  }
  if(cur + RAG_LIMIT < total){
    pg += '<button class="score-btn" onclick="loadRag('
        + (cur + RAG_LIMIT) + ')">下一页 →</button>';
  }
  pg += '</span>';
  $('ragPager').innerHTML = pg;
}

function esc(s){
  // 只转义会破坏 HTML 属性的字符；按钮参数走 data-* 属性，无需引号转义
  return String(s||'').split('&').join('&amp;')
                    .split('"').join('&quot;')
                    .split('<').join('&lt;').split('>').join('&gt;');
}


// 事件委托：列表内所有含 data-hash 的按钮
document.addEventListener('click', function(ev){
  const btn = ev.target.closest('button[data-hash]');
  if(!btn) return;

  const sid = btn.getAttribute('data-sid') || '';
  const hash = btn.getAttribute('data-hash') || '';

  // 看原文
  if(btn.classList.contains('view-body')){
    ev.preventDefault();
    viewBody(sid, hash);
    return;
  }

  // 评分
  const sv = btn.getAttribute('data-score');
  if(sv === null) return;
  ev.preventDefault();
  const score = (sv === 'null') ? null : parseInt(sv, 10);
  scoreRec(sid, hash, score);
});

async function scoreRec(session, hash, score){
  if(!session || !hash){
    console.warn('scoreRec 参数缺失', {session, hash, score});
    return;
  }
  try{
    const r = await fetch('/admin/rag/score', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({session: session, hash: hash, score: score})
    });
    if(!r.ok){
      const txt = await r.text();
      console.warn('评分接口返回', r.status, txt.slice(0, 200));
      return;
    }
    const d = await r.json();
    if(d.ok){
      renderRagStats(d.stats);
      loadRag(RAG_OFFSET);   // 保持当前页，不跳回第一页
    }
  }catch(e){
    console.warn('评分请求失败', e.message);
  }
}

async function viewBody(session, hash){
  try{
    const p = new URLSearchParams({session, hash});
    const r = await fetch('/admin/rag/body?' + p.toString());
    const d = await r.json();
    if(d.error){ alert(d.error.message || '读取失败'); return; }

    const html = '<div style="font-size:12px;color:var(--fg-dim);margin-bottom:8px">'
      + d.kind + ' · seq=' + d.seq + ' · ' + fmtNum(d.units) + ' 单位'
      + (d.truncated ? '（已截断）' : '') + '</div>'
      + '<div class="prompt-box" style="max-height:420px">'
      + (d.body||'').replace(/</g,'&lt;') + '</div>';

    const w = window.open('', '_blank', 'width=800,height=600');
    w.document.write('<html><head><meta charset="utf-8">'
      + '<title>'+hash+'</title><style>body{background:var(--panel);color:var(--fg);'
      + 'font-family:system-ui;padding:16px}.prompt-box{background:var(--code-bg);'
      + 'border:1px solid var(--border-soft);border-radius:4px;padding:12px;'
      + 'font-family:ui-monospace,monospace;font-size:11px;white-space:pre-wrap;'
      + 'overflow-y:auto}</style></head><body>' + html + '</body></html>');
    w.document.close();
  }catch(e){ alert('读取失败: ' + e.message); }
}

function shortSid(s){
  return String(s||'').replace(/^session-/, '').replace(/^fp-/, '').slice(0, 14);
}

// ══ 整理 ══
async function runConsolidate(){
  const btn = $('clBtn');
  const st = $('clStatus');
  const mode = $('clMode').value;
  const scope = $('clScope').value;

  btn.disabled = true;
  btn.textContent = '整理中…';
  st.className = 'show';
  st.innerHTML = '<div class="line">正在整理，'
    + (mode === 'llm' ? '模型提炼较慢，请耐心等待…' : '规则提炼，几秒即可…')
    + '</div>';

  const body = {mode};
  if(scope) body.session = scope;

  const t0 = Date.now();
  try{
    const r = await fetch('/admin/rag/consolidate', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    const d = await r.json();
    const el = ((Date.now()-t0)/1000).toFixed(1);

    if(!d.ok){
      st.innerHTML = '<div class="line err">失败：'
        + ((d.error && d.error.message) || JSON.stringify(d.error)) + '</div>';
      return;
    }

    let html = '<div class="line ok">✓ 完成，耗时 ' + el + 's</div>';
    (d.results||[]).forEach(x => {
      if(x.error){
        html += '<div class="line err">  ' + shortSid(x.session)
             + ' 失败: ' + x.error + '</div>';
      } else {
        html += '<div class="line">  ' + shortSid(x.session)
             + '  ' + fmtNum(x.origRecords) + '条 → '
             + x.groups + '组 → ' + x.topics + '主题'
             + '  压缩 ' + x.ratioGroup + 'x / ' + x.ratioTopic + 'x'
             + '  (' + (x.method === 'llm' ? '模型' : '规则') + ')</div>';
      }
    });
    st.innerHTML = html;

    loadRagTopics();
    loadRag(0);
  }catch(e){
    st.innerHTML = '<div class="line err">请求失败: ' + e.message + '</div>';
  }finally{
    btn.disabled = false;
    btn.textContent = '开始整理';
  }
}

// ══ 清理 ══
// ══ 自动评分 ══
async function runAutoScore(preview){
  const st = $('asStatus');
  const limit = parseInt($('asLimit').value, 10) || 0;
  const rescore = $('asRescore').value === '1';
  const scope = $('rfSession') ? $('rfSession').value : '';

  if(!preview){
    const n = limit === 0 ? '全部未评分记录' : ('前 ' + limit + ' 条');
    let msg = '将调用评分模型给「' + n + '」打分。';
    if(rescore) msg += ' 注意：会覆盖现有分数（含人工评分）。';
    msg += ' 评分越多耗时越久（约 8 条/批）。继续？';
    if(!confirm(msg)) return;
  }

  st.className = 'show';
  st.innerHTML = '<div class="line">' + (preview ? '预览评分中…' : '正在评分，请稍候…')
    + '</div>';

  const body = {preview: preview, limit: limit, rescore: rescore};
  if(scope) body.session = scope;

  const t0 = Date.now();
  try{
    const r = await fetch('/admin/rag/autoscore', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    const d = await r.json();
    const el = ((Date.now()-t0)/1000).toFixed(1);

    if(!d.ok){
      st.innerHTML = '<div class="line err">失败：'
        + ((d.error && d.error.message) || JSON.stringify(d.error)) + '</div>';
      return;
    }

    const res = d.result || {};
    let html = '<div class="line ok">✓ ' + (d.message || '完成') + '</div>';
    html += '<div class="line">  总数 ' + (res.total || 0)
         +  '  已评 ' + (res.scored || 0)
         +  '  跳过 ' + (res.skipped || 0);
    if(res.failed) html += '  失败批 ' + res.failed;
    html += '</div>';
    if(res.batches){
      html += '<div class="line">  分 ' + res.batches + ' 批，每批 '
           +  (res.batchSize || 8) + ' 条，并发 ' + (res.concurrency || 4)
           +  '</div>';
    }
    if(d.preview){
      html += '<div class="line" style="color:var(--warn2)">（预览模式，未写入数据库）</div>';
    }
    st.innerHTML = html;

    if(!d.preview){ setTimeout(function(){ loadRag(0); }, 400); }
  }catch(e){
    st.innerHTML = '<div class="line err">请求失败: ' + e.message + '</div>';
  }
}


async function runClean(preview){
  const st = $('clnStatus');
  const level = $('clnLevel').value;
  const score = $('clnScore').value;

  if(!preview){
    const msg = [
      '将删除不符合「知识」标准的记录。',
      '',
      '清理档位：' + level,
      (score !== '' ? '同时清理评分 ≤' + score + ' 的记录' : ''),
      '',
      '删除后不可恢复，确定继续？'
    ].filter(function(x){ return x !== ''; }).join('\n');
    if(!confirm(msg)) return;
  }

  st.className = 'show';
  st.innerHTML = '<div class="line">' + (preview ? '正在预览…' : '正在清理…')
    + '</div>';

  const body = {level: level, preview: preview};
  if(score !== '') body.byScore = parseInt(score);
  if(!preview) body.vacuum = true;

  try{
    const r = await fetch('/admin/rag/clean', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    const d = await r.json();

    if(!d.ok){
      st.innerHTML = '<div class="line err">失败：'
        + ((d.error && d.error.message) || JSON.stringify(d.error)) + '</div>';
      return;
    }

    let html = '';
    if(d.preview){
      html += '<div class="line warn">预览：' + d.message + '</div>';
      Object.keys(d.byReason || {}).forEach(k => {
        html += '<div class="line">  ' + k + ': ' + d.byReason[k] + ' 条</div>';
      });
      if(d.samples && d.samples.length){
        html += '<div class="line" style="margin-top:6px">样本：</div>';
        d.samples.slice(0, 10).forEach(s => {
          const pv = String(s.preview || '').replace(/</g, '&lt;').slice(0, 40);
          html += '<div class="line">  [' + s.cat + '] '
               +  s.units + '字 ' + s.reason + '  ' + pv + '</div>';
        });
      }
    } else {
      html += '<div class="line ok">✓ ' + d.message + '</div>';
      Object.keys(d.byReason || {}).forEach(k => {
        html += '<div class="line">  ' + k + ': ' + d.byReason[k] + ' 条</div>';
      });
      if(d.left){
        html += '<div class="line">  剩余 ' + fmtNum(d.left.records)
             +  ' 条 / ' + fmtNum(d.left.units) + ' 单位</div>';
      }
      setTimeout(function(){ loadRag(0); loadRagTopics(); }, 600);
    }
    st.innerHTML = html;
  }catch(e){
    st.innerHTML = '<div class="line err">请求失败: ' + e.message + '</div>';
  }
}

async function loadRagTopics(){
  const sid = $('rfSession') ? $('rfSession').value : '';
  const p = new URLSearchParams();
  if(sid) p.set('session', sid);

  try{
    const r = await fetch('/admin/rag/topics?' + p.toString());
    const d = await r.json();
    const box = $('ragTopics');
    const topics = d.topics || [];

    if(!topics.length){
      box.innerHTML = '<div class="hint" style="padding:14px;'
        + 'border:1px dashed var(--border);border-radius:6px">'
        + '还没有整理结果。运行 <code>python rag_consolidate.py --session ...</code>'
        + ' 生成分组摘要与主题方法论。</div>';
      return;
    }

    let html = '';
    topics.forEach(t => {
      html += '<div class="topic-card">';
      html += '<h4>' + t.biz
           +  '<span class="meta">' + t.groups + ' 组 · '
           +  fmtNum(t.unitsBefore) + ' → ' + fmtNum(t.unitsAfter)
           +  ' 单位 (' + t.ratio + 'x)</span></h4>';
      if(t.keywords && t.keywords.length){
        html += '<div style="font-size:11px;color:var(--fg-dim);margin-bottom:6px">'
             +  t.keywords.map(k=>'#'+k).join(' ') + '</div>';
      }
      html += '<div class="meth">'
           +  (t.methodology||'').replace(/</g,'&lt;') + '</div>';
      html += '</div>';
    });
    box.innerHTML = html;
  }catch(e){
    $('ragTopics').innerHTML = '<div class="hint" style="color:var(--err)">'
      + '加载失败: ' + e.message + '</div>';
  }
}

// ── Tab 切换 ──
function switchTab(name){
  if(name === 'runtime') setTimeout(loadRuntime, 60);
  if(name === 'chat') setTimeout(chatLoad, 60);
  if(name === 'permissions') setTimeout(loadPermissions, 60);
  // 工具目录配置在「设置」页内（不是独立页）
  if(name === 'settings') setTimeout(loadToolset, 80);
  if(name === 'selfevo') setTimeout(seLoad, 60);
  if(name === 'cost') setTimeout(loadCost, 60);
  if(name === 'rag'){ setTimeout(function(){ loadRag(0); loadRagTopics(); }, 60); }

  // ★ 侧边栏用的是 .side-item（不是 .tab-btn）。
  //   之前这里只切 .tab-btn，导致侧边栏高亮永远停在 HTML 里
  //   硬编码的 active（设置），点别的菜单也不变。
  document.querySelectorAll('.side-item[data-tab]').forEach(function(b){
    b.classList.toggle('active', b.dataset.tab === name);
  });
  // 兼容旧式顶部分页（如果存在）
  document.querySelectorAll('.tab-btn').forEach(function(b){
    b.classList.toggle('active', b.dataset.tab === name);
  });

  document.querySelectorAll('.tab-pane').forEach(function(p){
    p.classList.remove('active');
  });
  var pane = $('pane' + name.charAt(0).toUpperCase() + name.slice(1));
  if(pane) pane.classList.add('active');

  try{ localStorage.setItem('glassbox-tab', name); }catch(e){}
}

// 恢复上次浏览的页签（刷新后不高亮错位）
function restoreTab(){
  var last = '';
  try{ last = localStorage.getItem('glassbox-tab') || ''; }catch(e){}
  if(!last) return;
  // 只恢复到确实存在的页签
  var pane = $('pane' + last.charAt(0).toUpperCase() + last.slice(1));
  if(pane) switchTab(last);
}

// ── 成本对比 ──
async function loadCost(){
  try{
    const r = await fetch('/admin/cost?limit=300');
    const d = await r.json();
    renderCost(d);
  }catch(e){
    $('costSection').innerHTML =
      '<div class="hint" style="color:var(--err)">读取成本数据失败: '
      + e.message + '</div>';
  }
}

function fmtNum(n){
  if(n === undefined || n === null) return '-';
  return Number(n).toLocaleString('en-US');
}

function pctClass(p){
  if(p >= 60) return 'pct-good';
  if(p >= 30) return 'pct-mid';
  return 'pct-bad';
}

function miniBars(before, after){
  // 用 20 格表示：红=治理后占比，绿=节省占比
  const total = 20;
  const keep = before > 0 ? Math.max(0, Math.round(after / before * total)) : 0;
  const saved = total - keep;
  let h = '<span class="mini-bars">';
  // 红色表示仍需发送的部分
  for(let i=0;i<keep;i++) h += '<span style="background:var(--err)"></span>';
  // 绿色表示被治理掉的部分
  for(let i=0;i<saved;i++) h += '<span style="background:var(--ok)"></span>';
  return h + '</span>';
}

function renderCost(d){
  const box = $('costSection');

  // 更新 tab 上的请求数徽章
  const badge = $('costCnt');
  if(badge){
    const n = (d.total && d.total.requests) || 0;
    if(n > 0){
      badge.textContent = n;
      badge.style.display = 'inline-block';
    } else {
      badge.style.display = 'none';
    }
  }

  if(d.empty){
    box.innerHTML = '<div class="hint" style="padding:14px;'
      + 'border:1px dashed var(--border);border-radius:6px">'
      + d.note + '</div>';
    return;
  }

  const t = d.total;
  let html = '';

  // ── KPI 卡片 ──
  html += '<div class="cost-kpi">';
  html += '<div class="cost-card"><div class="k">请求数</div>'
       +  '<div class="v">'+fmtNum(t.requests)+'</div></div>';
  html += '<div class="cost-card"><div class="k">治理前 token</div>'
       +  '<div class="v">'+fmtNum(t.tokBefore)+'</div></div>';
  html += '<div class="cost-card good"><div class="k">治理后 token</div>'
       +  '<div class="v">'+fmtNum(t.tokAfter)+'</div></div>';
  html += '<div class="cost-card good"><div class="k">同口径节省</div>'
       +  '<div class="v">'+t.pct+'<span class="u">%</span></div></div>';
  html += '</div>';
  html += '<div class="hint" style="margin-top:-4px">'
       +  '同口径 = 只对比客户端原有内容（系统提示词 + 工具 + 历史）。'
       +  '代理注入的 <code>rag_*</code> 核心工具属于新增能力，单独列出不计入节省。</div>';

  // 内部请求提示
  if(d.internal && d.internal.requests > 0){
    html += '<div class="hint" style="margin-top:6px;padding:8px 10px;'
         +  'background:var(--code-bg);border-left:2px solid var(--warn2);border-radius:4px">'
         +  '<b style="color:var(--warn2)">已排除 '
         +  d.internal.requests + ' 次客户端内部请求</b>'
         +  '（会话标题生成等，' + fmtNum(d.internal.before) + ' → '
         +  fmtNum(d.internal.after) + ' 单位）。'
         +  '这些不是真实用户任务，不参与业务治理统计。</div>';
  }

  // ── 总节省条 ──
  const keepPct = t.before > 0 ? (t.after / t.before * 100) : 0;
  html += '<div class="bar-row">';
  html += '<div class="bar-label"><span>治理前 '+fmtNum(t.before)
       +  ' 单位</span><span>治理后 '+fmtNum(t.after)+' 单位</span></div>';
  html += '<div class="bar-track">';
  html += '<div class="bar-after" style="width:'+keepPct+'%"></div>';
  html += '<div class="bar-saved" style="width:'+(100-keepPct)+'%"></div>';
  html += '</div></div>';

  // ── 按主题表 ──
  html += '<h3 style="font-size:13px;color:var(--fg-mute);margin:18px 0 8px">'
       +  '按业务主题</h3>';
  html += '<table class="cost-tbl"><thead><tr>'
       +  '<th>主题</th><th>次数</th><th style="text-align:right">治理前</th>'
       +  '<th style="text-align:right">治理后</th>'
       +  '<th style="text-align:right">节省</th><th>比例</th>'
       +  '<th>组成（系统/工具/历史）</th></tr></thead><tbody>';

  (d.byBiz||[]).forEach(b => {
    const c = b.consists || {};
    const sys = c.system || {}, tl = c.tools || {}, hs = c.history || {};
    const parts = [];
    if(sys.before) parts.push('系统 '+fmtNum(sys.after)+'/'+fmtNum(sys.before));
    if(tl.before){
      let t = '工具 '+fmtNum(tl.after)+'/'+fmtNum(tl.before);
      if(tl.coreAdded) t += ' <span style="color:var(--warn)">+核心'
        + fmtNum(tl.coreAdded) + '</span>';
      parts.push(t);
    }
    if(hs.before) parts.push('历史 '+fmtNum(hs.after)+'/'+fmtNum(hs.before));

    html += '<tr>';
    html += '<td>'+b.biz+'</td>';
    html += '<td class="num">'+b.requests+'</td>';
    html += '<td class="num">'+fmtNum(b.tokBefore)+'</td>';
    html += '<td class="num">'+fmtNum(b.tokAfter)+'</td>';
    html += '<td class="num '+pctClass(b.savedPct)+'">'+b.savedPct+'%</td>';
    html += '<td>'+miniBars(b.before, b.after)+'</td>';
    html += '<td style="font-size:10px;color:var(--fg-dim)">'
         +  parts.join(' · ') + '</td>';
    html += '</tr>';
  });
  html += '</tbody></table>';

  // ── 明细 ──
  html += '<h3 style="font-size:13px;color:var(--fg-mute);margin:18px 0 8px">'
       +  '最近请求明细 <span style="font-size:11px;color:var(--fg-dark)">'
       +  '（点击展开看实际提示词）</span></h3>';

  (d.items||[]).slice(0, 40).forEach((it, i) => {
    const c = it.consists || {};
    const sys = c.system || {}, tl = c.tools || {}, hs = c.history || {};
    const when = it.at ? new Date(it.at).toLocaleTimeString('zh-CN') : '';

    html += '<details class="cost-item">';
    html += '<summary>';
    html += '<span style="color:var(--fg-dim);min-width:60px;font-size:11px">'
         +  when + '</span>';
    html += '<span style="flex:1;overflow:hidden;text-overflow:ellipsis;'
         +  'white-space:nowrap">' + (it.task || '(无任务文本)') + '</span>';
    if(it.isInternal){
      html += '<span class="tag-mode" style="background:var(--warn-bg);'
           +  'color:var(--warn2)">内部请求</span>';
    } else {
      html += '<span class="tag-mode">' + it.biz + '</span>';
    }
    html += '<span style="font-family:ui-monospace;font-size:11px">';
    html += fmtNum(it.tokBefore) + ' <span class="arrow">→</span> '
         +  fmtNum(it.tokAfter) + ' token</span>';
    html += '<span class="'+pctClass(it.savedPct)+'" style="font-size:11px;'
         +  'min-width:46px;text-align:right">-' + it.savedPct + '%</span>';
    html += '</summary>';

    html += '<div class="cost-body">';

    // 组成明细
    html += '<div class="row2"><div class="k2">系统提示词</div><div>'
         +  fmtNum(sys.before) + ' <span class="arrow">→</span> '
         +  fmtNum(sys.after) + ' 单位 '
         +  '<span class="tag-mode">'+(sys.mode||'keep')+'</span></div></div>';
    html += '<div class="row2"><div class="k2">客户端工具</div><div>'
         +  fmtNum(tl.before) + ' <span class="arrow">→</span> '
         +  fmtNum(tl.after) + ' 单位'
         +  (tl.countBefore !== undefined && tl.countBefore !== null
             ? '（'+tl.countBefore+' → '+(tl.countAfter??'-')+' 个）' : '')
         +  '</div></div>';
    if(tl.coreAdded){
      html += '<div class="row2"><div class="k2">核心工具新增</div><div>'
           +  '<span style="color:var(--warn)">+'+fmtNum(tl.coreAdded)+' 单位'
           +  (tl.coreCount ? '（'+tl.coreCount+' 个 rag_* 工具）' : '')
           +  '</span> <span style="color:var(--fg-dim);font-size:11px">'
           +  '换取历史检索能力，非退化</span></div></div>';
    }
    html += '<div class="row2"><div class="k2">历史消息</div><div>'
         +  fmtNum(hs.before) + ' <span class="arrow">→</span> '
         +  fmtNum(hs.after) + ' 单位 '
         +  '<span class="tag-mode">'+(hs.mode||'full')+'</span>'
         +  (hs.quantified ? '（量化 '+hs.quantified+' 条）' : '')
         +  '</div></div>';
    html += '<div class="row2"><div class="k2">同口径节省</div><div><b>'
         +  fmtNum(it.before) + ' <span class="arrow">→</span> '
         +  fmtNum(it.after) + ' 单位</b>（≈'+fmtNum(it.tokAfter)
         +  ' token）</div></div>';
    if(it.submit){
      html += '<div class="row2"><div class="k2">实际提交</div><div>'
           +  fmtNum(it.submit) + ' 单位（≈'+fmtNum(Math.round(it.submit/1.8))
           +  ' token）<span style="color:var(--fg-dim);font-size:11px">'
           +  ' 含核心工具</span></div></div>';
    }
    html += '<div class="row2"><div class="k2">模型</div><div>'
         +  (it.model||'-') + '</div></div>';
    if(it.session){
      html += '<div class="row2"><div class="k2">会话</div><div style="'
           +  'font-family:ui-monospace;font-size:11px;color:var(--fg-dim)">'
           +  it.session + '</div></div>';
    }

    // ── 提示词对比（明确区分系统提示词与用户提问）──
    const sm = it.sample || {};

    // 内部请求警告
    if(it.isInternal || sm.isInternal){
      html += '<div style="background:var(--code-bg);border-left:2px solid var(--warn2);'
           +  'padding:8px 10px;border-radius:4px;margin:8px 0;font-size:11px">'
           +  '⚠ 这是客户端内部请求（'
           +  (it.internalKind || sm.internalKind || '未知') + '），'
           +  '不是真实用户任务。</div>';
    }

    // ① 系统提示词（被治理的部分）
    if(sm.systemBefore || sm.systemAfter){
      const sbU = sm.systemBeforeUnits || 0;
      const saU = sm.systemAfterUnits || 0;
      const mode = sm.systemMode || 'keep';
      const savedPct = sbU > 0 ? Math.round((1 - saU/sbU)*100) : 0;

      html += '<div style="margin-top:12px;font-size:12px;color:var(--accent);'
           +  'font-weight:500">① 系统提示词'
           +  ' <span class="tag-mode">'+mode+'</span>'
           +  ' <span style="color:var(--fg-dim);font-size:11px">'
           +  fmtNum(sbU)+' → '+fmtNum(saU)+' 单位'
           +  (savedPct ? '（省 '+savedPct+'%）' : '') + '</span></div>';

      html += '<div style="font-size:11px;color:var(--fg-dim);margin:6px 0 2px">'
           +  '客户端原始提交：</div>';
      html += '<div class="prompt-box" style="max-height:140px;'
           +  'border-color:var(--err-dim)">'
           +  (sm.systemBefore||'(无系统提示词)').replace(/</g,'&lt;')
           +  '</div>';

      html += '<div style="font-size:11px;color:var(--fg-dim);margin:8px 0 2px">'
           +  '治理后提交：</div>';
      html += '<div class="prompt-box" style="max-height:140px;'
           +  'border-color:var(--ok-dim)">'
           +  (sm.systemAfter||'(无系统提示词)').replace(/</g,'&lt;')
           +  '</div>';
    }

    // ② 用户提问（不被治理改动）
    if(sm.userQuestion){
      html += '<div style="margin-top:12px;font-size:12px;color:var(--ok);'
           +  'font-weight:500">② 用户提问'
           +  ' <span style="color:var(--fg-dim);font-size:11px;font-weight:400">'
           +  '（原样保留，不做替换）</span></div>';
      html += '<div class="prompt-box" style="max-height:120px">'
           +  (sm.userQuestion+'').replace(/</g,'&lt;') + '</div>';
    } else if(sm.rawTask && !it.isInternal){
      html += '<div style="margin-top:12px;font-size:12px;color:var(--ok);'
           +  'font-weight:500">② 用户提问</div>';
      html += '<div class="prompt-box" style="max-height:120px">'
           +  (sm.rawTask+'').replace(/</g,'&lt;') + '</div>';
    }

    html += '</div></details>';
  });

  // 说明
  html += '<div class="hint" style="margin-top:12px">'
       +  (d.currency || '') + '<br>'
       +  '每次请求的明细记在 <code>~/.glassbox/proxy-events.jsonl</code>，'
       +  '可 <code>tail -f</code> 实时查看。</div>';

  html += '<button class="copy-btn" style="margin-top:10px" '
       +  'onclick="clearCost()">归档并清空成本记录</button>';

  box.innerHTML = html;
}

async function clearCost(){
  if(!confirm('将现有成本记录归档为 .old 并清空，继续？')) return;
  try{
    const r = await fetch('/admin/cost/clear',{method:'POST',
      headers:{'Content-Type':'application/json'}, body:'{}'});
    const d = await r.json();
    if(d.ok){ loadCost(); }
  }catch(e){ alert('清空失败: '+e.message); }
}

// ── 接入信息（baseURL / SK 复制）──
async function loadEndpoint(){
  try{
    const r = await fetch('/admin/endpoint');
    const d = await r.json();
    renderEndpoint(d);
  }catch(e){
    $('epCards').innerHTML =
      '<div class="hint" style="color:var(--err)">读取接入信息失败: '
      + e.message + '</div>';
  }
}

function renderEndpoint(d){
  const box = $('epCards');
  let html = '';

  // 每个 baseURL 一张卡片
  (d.endpoints||[]).forEach((ep, i) => {
    const id = 'ep'+i;
    html += '<div class="ep-card">';
    html += '<div class="ep-label">'+ep.label+'</div>';
    html += '<div class="ep-row">'
         +  '<span class="ep-key">baseURL</span>'
         +  '<input id="'+id+'_url" readonly value="'+ep.baseUrl+'">'
         +  '<button class="copy-btn" onclick="copyField(&quot;'+id+'_url&quot;,this)">复制</button>'
         +  '</div>';
    html += '</div>';
  });

  // SK 与 model 合并一张卡
  const skVal = d.sk || '';
  const skDisplay = d.requireSk
    ? (skVal ? skVal : '（未设置，请在上方填写）')
    : '（未开启校验，可留空）';
  const skReadonly = (d.requireSk && skVal) ? '' : 'readonly';

  html += '<div class="ep-card">';
  html += '<div class="ep-label">密钥与模型</div>';
  html += '<div class="ep-row">'
       +  '<span class="ep-key">apiKey</span>'
       +  '<input id="ep_sk" readonly value="'+skDisplay+'">'
       +  '<button class="copy-btn"'
       +  (d.requireSk && skVal ? '' : ' disabled style="opacity:.4"')
       +  ' onclick="copyField(&quot;ep_sk&quot;,this)">复制</button>'
       +  '</div>';
  html += '<div class="ep-row">'
       +  '<span class="ep-key">model</span>'
       +  '<input id="ep_model" readonly value="'+d.alias+'">'
       +  '<button class="copy-btn" onclick="copyField(&quot;ep_model&quot;,this)">复制</button>'
       +  '</div>';
  html += '</div>';

  if(d.note){
    html += '<div class="hint" style="margin-top:8px">'+d.note+'</div>';
  }

  box.innerHTML = html;
}

function copyField(inputId, btn){
  const el = $(inputId);
  if(!el) return;
  const val = el.value || '';
  if(!val || val.indexOf('（') === 0) {
    btn.textContent = '无内容';
    setTimeout(()=>{ btn.textContent='复制'; }, 1200);
    return;
  }

  const done = () => {
    btn.textContent = '已复制';
    btn.classList.add('done');
    setTimeout(()=>{
      btn.textContent = '复制';
      btn.classList.remove('done');
    }, 1500);
  };

  // 优先用 clipboard API（需要 https 或 localhost）
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(val).then(done).catch(()=>{
      fallbackCopy(el, done);
    });
  } else {
    fallbackCopy(el, done);
  }
}

function fallbackCopy(el, done){
  el.removeAttribute('readonly');
  el.select();
  el.setSelectionRange(0, 99999);
  try{
    const ok = document.execCommand('copy');
    if(ok) done();
  }catch(e){ /* ignore */ }
  el.setAttribute('readonly','');
  window.getSelection().removeAllRanges();
}

// ── 环境安装 ──
async function loadEnv(){
  try{
    const r = await fetch('/admin/env');
    const d = await r.json();
    renderEnv(d);
  }catch(e){
    $('envStatus').textContent = '环境检查失败: ' + e.message;
  }
}

function renderEnv(d){
  const bar = $('envBar');
  const depsOk = d.depsOk;
  const modelOk = d.model && d.model.complete;

  bar.className = (depsOk && modelOk) ? 'ok' : 'warn';

  let html = '';
  // 依赖
  html += '<span class="badge ' + (depsOk?'badge-ok':'badge-no') + '">'
       + (depsOk ? '✓ 依赖就绪' : '✗ 依赖缺失') + '</span>';
  // 模型
  html += '<span class="badge ' + (modelOk?'badge-ok':'badge-no') + '">'
       + (modelOk ? '✓ 模型就绪' : '✗ 模型缺失') + '</span>';
  if(modelOk){
    const mb = (d.model.totalBytes/1048576).toFixed(0);
    html += '<span style="color:var(--fg-dim)">(' + mb + ' MB)</span>';
  }
  $('envStatus').innerHTML = html;

  // 按钮显隐
  $('btnInstall').style.display  = depsOk ? 'none' : 'inline-block';
  $('btnDownload').style.display = modelOk ? 'none' : 'inline-block';
  $('btnVerify').style.display   = (depsOk && modelOk) ? 'inline-block' : 'none';

  // 下载地址输入框（模型缺失时显示）
  $('envUrlBox').style.display = modelOk ? 'none' : 'block';
  if(!modelOk && d.defaultUrl && !$('envUrl').placeholder.includes('http')){
    $('envUrl').placeholder = '默认: ' + d.defaultUrl;
  }
}

async function envAction(action){
  const logs = $('envLogs');
  const prog = $('envProgress');
  const btns = ['btnInstall','btnDownload','btnVerify'];

  btns.forEach(id => { const b=$(id); if(b) b.disabled = true; });
  logs.style.display='block';
  logs.textContent='';
  prog.style.display='block';

  const labels = {install:'安装依赖中…', download:'下载模型中…', verify:'验证中…'};
  prog.textContent = labels[action] || '处理中…';

  const body = {action};
  if(action==='download'){
    const u = $('envUrl').value.trim();
    if(u) body.url = u;
  }

  try{
    const r = await fetch('/admin/env', {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d = await r.json();

    if(d.logs){
      logs.textContent = d.logs.join('\n');
      logs.scrollTop = logs.scrollHeight;
    }
    if(d.message){
      logs.textContent += (logs.textContent?'\n':'') + d.message;
    }

    prog.textContent = d.ok ? '完成 ✓' : '未完成，请查看日志';
    prog.style.color = d.ok ? 'var(--ok)' : 'var(--err)';

    if(d.env) renderEnv(d.env);
  }catch(e){
    prog.textContent = '请求失败: ' + e.message;
    prog.style.color = 'var(--err)';
  }finally{
    btns.forEach(id => { const b=$(id); if(b) b.disabled = false; });
  }
}

function toggleScoringBackend(){
  var be = ($('s_backend') || {}).value || 'openai';
  var rbeRaw = ($('s_rbackend') || {}).value || '';
  // 记录评分后端留空时：工具用 laya 则记录默认走 openai（laya 不适合记录）
  var rbe = rbeRaw || (be === 'laya' ? 'openai' : be);
  var oBox = $('scoringOpenAIBox');
  var lBox = $('scoringLayaBox');
  var tip = $('s_backendTip');

  // ★ OpenAI 那组输入框（url/sk/model）必须满足两个后端中任一需要它：
  //   工具评分用 openai，或记录评分用 openai（含留空推导出的 openai）。
  //   否则用户选 laya 后这组被隐藏，记录评分就没法填大模型了。
  var needOpenAI = (be === 'openai') || (rbe === 'openai');
  if(oBox) oBox.style.display = needOpenAI ? 'block' : 'none';
  if(lBox) lBox.style.display = (be === 'laya') ? 'block' : 'none';
  // 本地模型区块：记录评分选 local 时显示
  var lmBox = $('scoringLocalBox');
  if(lmBox) lmBox.style.display = (rbe === 'local') ? 'block' : 'none';
  if(rbe === 'local') setTimeout(localModelProbe, 200);

  // 两个后端的阈值各自独立，切换时不做覆盖：
  //   面板填的 laya=30 会一直保持，切回 openai 仍用它自己的 80

  if(tip){
    if(be === 'openai'){
      tip.innerHTML = '调 OpenAI 兼容接口打分。<b>分片并发</b>（默认每片 25 个工具、'
        + '并发 6），实测比串行快 8 倍。精度最高，但小模型延迟波动大（7-76 秒/片）。';
    } else {
      tip.innerHTML = '调 <b>laya 决策模型</b>（fastapi /v1/systemone）打分。'
        + '<b>一次请求提交全部工具</b>（laya 最优用法，实测 47ms/个）。'
        + '速度快，但精度有限（48-75%），倾向高召回。';
    }
  }
}

async function checkLayaScoring(){
  var box = $('s_layaStatus');
  box.textContent = '检查中…';
  try{
    var r = await fetch('/admin/laya/probe');
    var d = await r.json();
    if(d.ready){
      var ms = d.decision ? d.decision.ms : 0;
      box.innerHTML = '<span style="color:var(--ok)">\u2713 可用</span> '
        + '<span style="color:var(--fg-dim)">' + (d.configured || '') + '</span> '
        + '<span style="color:var(--fg-dim)">' + ms + 'ms</span>';
    } else {
      box.innerHTML = '<span style="color:var(--err)">\u2717 不可用</span> '
        + '<span style="color:var(--fg-dim)">请先在 ③-b 配置 laya 服务地址</span>';
    }
  }catch(e){
    box.innerHTML = '<span style="color:var(--err)">检查失败: ' + e.message + '</span>';
  }
}

function toggleLayaDeploy(){
  var el = $('layaDeploy');
  if(!el) return;
  el.style.display = (el.style.display === 'none') ? 'block' : 'none';
}

// ══ laya 部署命令生成 ══
function genLayaCmd(){
  var repo = ($('dp_repo').value || '').trim();
  var dir = ($('dp_dir').value || 'laya-cpu-docker').trim();
  var image = ($('dp_image').value || '').trim();
  var port = ($('dp_port').value || '58181').trim();
  var maxLoaded = ($('dp_maxloaded').value || '3').trim();
  var threads = ($('dp_threads').value || '8').trim();
  var mem = ($('dp_mem').value || '8g').trim();
  var mount = ($('dp_mount').value || '').trim();
  var models = ($('dp_models').value || 'english,multilingual,typed-decisions').trim();

  var L = [];
  L.push('# ═══ laya-cpu 自托管部署 ═══');
  L.push('');
  L.push('# 1. 克隆仓库');
  L.push('git clone ' + repo);
  L.push('cd ' + dir);
  L.push('');
  L.push('# 2. 写入环境配置（.env）');
  L.push('cat > .env <<EOF');
  L.push('LAYA_DEVICE=cpu');
  L.push('LAYA_MODELS=' + models);
  L.push('LAYA_PRELOAD=1');
  L.push('LAYA_AUTO_TASK=1');
  L.push('LAYA_MAX_LOADED=' + maxLoaded);
  L.push('LAYA_THREADS=' + threads);
  L.push('LAYAHOST=0.0.0.0');
  L.push('LAYA_PORT=8000');
  L.push('HF_HUB_OFFLINE=1');
  L.push('EOF');
  L.push('');
  L.push('# 3. 启动（端口 ' + port + '，内存上限 ' + mem + '）');
  var BS = '\\';   // 反斜杠字符（用于 shell 续行）
  if(mount){
    L.push('docker run -d --name laya-cpu ' + BS);
    L.push('  --restart unless-stopped ' + BS);
    L.push('  --memory ' + mem + ' ' + BS);
    L.push('  -p ' + port + ':8000 ' + BS);
    L.push('  -v ' + mount + ':/models:ro ' + BS);
    L.push('  --env-file .env ' + BS);
    L.push('  ' + image);
  } else {
    L.push('docker compose up -d');
    L.push('');
    L.push('# 若 compose 未配置端口/内存，改用：');
    L.push('# docker run -d --name laya-cpu --restart unless-stopped ' + BS);
    L.push('#   --memory ' + mem + ' -p ' + port + ':8000 ' + BS);
    L.push('#   --env-file .env ' + image);
  }
  L.push('');
  L.push('# 4. 等待加载（约 240 秒），然后验证');
  L.push('curl http://127.0.0.1:' + port + '/health');
  L.push('');
  L.push('# 5. 测试决策能力');
  // 用变量承载 shell 需要的特殊字符，避免手写转义出错
  var SQ = String.fromCharCode(39);   // '
  L.push('curl -X POST http://127.0.0.1:' + port + '/v1/systemone ' + BS);
  L.push('  -H "Content-Type: application/json" ' + BS);
  L.push('  -H "Authorization: Bearer sk-test" ' + BS);
  L.push("  -d " + SQ + '{"state":"default","questions":');
  L.push('       {"q1":{"type":"noul","instructions":"test"}}}' + SQ);
  L.push('');
  L.push('# 6. 在面板「服务地址」填：http://<本机IP>:' + port);
  L.push('#    然后点「探测服务状态」');

  $('layaCmdText').textContent = L.join('\n');
  $('layaCmd').style.display = 'block';
}

function copyLayaCmd(){
  var el = $('layaCmdText');
  if(!el || !el.textContent) { genLayaCmd(); el = $('layaCmdText'); }
  var txt = el.textContent || '';
  if(!txt) return;
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(txt).then(function(){
      var btn = event && event.target;
      if(btn){ var o = btn.textContent; btn.textContent = '已复制';
        setTimeout(function(){ btn.textContent = o; }, 1500); }
    }).catch(function(){
      var ta = document.createElement('textarea');
      ta.value = txt; document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); document.body.removeChild(ta);
    });
  } else {
    var ta = document.createElement('textarea');
    ta.value = txt; document.body.appendChild(ta); ta.select();
    document.execCommand('copy'); document.body.removeChild(ta);
  }
}

async function saveLayaDeploy(){
  var cfg = {
    repo: $('dp_repo').value,
    dir: $('dp_dir').value,
    image: $('dp_image').value,
    port: $('dp_port').value,
    maxLoaded: $('dp_maxloaded').value,
    threads: $('dp_threads').value,
    memory: $('dp_mem').value,
    mount: $('dp_mount').value,
    models: $('dp_models').value
  };
  try{
    var r = await fetch('/admin/laya/deploy', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(cfg)
    });
    var d = await r.json();
    if(d.ok){
      var st = $('lyStatus');
      st.innerHTML = '<div class="hint" style="color:var(--ok)">'
        + '\u2713 部署参数已保存</div>';
    } else {
      alert('保存失败: ' + ((d.error && d.error.message) || ''));
    }
  }catch(e){ alert('保存失败: ' + e.message); }
}

async function loadPaths(){
  var box = $('pathsInfo');
  if(!box) return;
  try{
    var r = await fetch('/admin/paths');
    var d = await r.json();
    if(d.error){ box.textContent = '读取失败: ' + d.error.message; return; }
    var html = '';
    html += '<span class="k">数据目录</span><span class="v">'
         + (d.dataDir || '') + '</span>';
    if(d.dataInProject) html += ' <span class="ok">\u2713 项目内</span>';
    else html += ' <span class="warn">\u26a0 项目外</span>';
    html += '<br><span class="k">数据库</span><span class="v">'
         + (d.dbPath || '') + '</span>';
    if(d.dbExists){
      html += ' <span class="ok">' + (d.dbSizeMB || 0) + ' MB';
      if(d.records != null) html += ' \u00b7 ' + d.records + ' 条';
      html += '</span>';
    } else {
      html += ' <span class="warn">未创建</span>';
    }
    html += '<br><span class="k">向量模型</span><span class="v">'
         + (d.modelDir || '') + '</span>';
    if(d.modelReady){
      html += ' <span class="ok">\u2713 ' + (d.modelSizeMB || 0) + ' MB</span>';
    } else {
      html += ' <span class="warn">未安装</span>';
    }
    html += '<br><span class="k">项目根</span><span class="v">'
         + (d.projectDir || '') + '</span>';
    box.innerHTML = html;
  }catch(e){
    box.textContent = '读取失败: ' + e.message;
  }
}

async function loadDeps(){
  var box = $('depsInfo');
  if(!box) return;
  try{
    var r = await fetch('/admin/deps');
    var d = await r.json();
    if(d.error){ box.textContent = '检查失败: ' + d.error.message; return; }
    var html = '<span class="k">依赖</span>';
    if(d.allInProject){
      html += '<span class="ok">\u2713 全部在项目内（可复制目录迁移）</span>';
    } else if(d.allOk){
      html += '<span class="warn">\u26a0 有依赖在项目外，迁移会丢</span>';
    } else {
      html += '<span style="color:var(--err)">\u2717 缺少: ' + d.missing.join(', ') + '</span>';
    }
    html += '<br><span class="k">包目录</span><span class="v">'
         + (d.pkgsDir || '') + '</span>';
    html += '<br><span class="k">Python</span>'
         + (d.pythonVersion || '') + ' \u00b7 ' + (d.python || '');
    html += '<br><span class="k">清单</span>';
    (d.deps || []).forEach(function(it){
      var tag = it.inProject ? '\u2713项目内'
              : (it.ok ? '\u26a0项目外' : '\u2717缺失');
      var col = it.inProject ? 'var(--ok)'
              : (it.ok ? 'var(--warn2)' : 'var(--err)');
      html += ' <span style="color:' + col + '">' + it.pip + '(' + tag + ')</span>';
    });
    box.innerHTML = html;
  }catch(e){
    box.textContent = '检查失败: ' + e.message;
  }
}

async function installDeps(){
  var box = $('depsInfo');
  if(!confirm('将把依赖安装到 .glassbox/pkgs（约 150MB，需数分钟）。' + '\n'
    + '这样整个项目目录可以复制迁移。继续？')) return;
  box.innerHTML = '<span class="warn">安装中，请稍候（可能需几分钟）…</span>';
  try{
    var r = await fetch('/admin/deps/install', {method:'POST'});
    var d = await r.json();
    if(d.ok){
      box.innerHTML = '<span class="ok">\u2713 ' + (d.message || '安装完成')
        + '</span>';
      setTimeout(loadDeps, 800);
    } else {
      box.innerHTML = '<span style="color:var(--err)">\u2717 '
        + (d.message || '安装失败') + '</span>';
    }
  }catch(e){
    box.innerHTML = '<span style="color:var(--err)">安装失败: ' + e.message + '</span>';
  }
}

async function probeLaya(){
  var box = $('lyStatus');
  box.innerHTML = '<div class="hint">探测中…</div>';
  try{
    var r = await fetch('/admin/laya/probe');
    var d = await r.json();
    if(d.error){
      box.innerHTML = '<div class="hint" style="color:var(--err)">'
        + (d.error.message || '探测失败') + '</div>';
      return;
    }
    var html = '<div style="font-size:12px;line-height:1.9">';
    (d.nodes || []).forEach(function(n){
      var cls = n.ok ? 'badge-ok' : 'badge-no';
      html += '<span class="badge ' + cls + '">'
           +  (n.ok ? '\u2713 \u53ef\u7528' : '\u2717 \u4e0d\u53ef\u7528')
           +  '</span> <code style="font-size:11px">' + n.url + '</code> '
           +  '<span style="color:var(--fg-dim);font-size:11px">' + n.ms + 'ms</span>';
      if(n.ok && n.info){
        var loaded = (n.info.loaded || []).join(', ');
        if(loaded){
          html += '<span style="color:var(--fg-dark);font-size:10px;margin-left:6px">'
               +  loaded + '</span>';
        }
      }
      if(n.error){
        html += '<div style="color:var(--warn);font-size:11px">'
             +  String(n.error).replace(/</g,'&lt;') + '</div>';
      }
      html += '<br>';
    });
    if(d.decision){
      if(d.decision.ok){
        html += '<div style="color:var(--ok);margin-top:6px">'
             +  '\u2713 \u51b3\u7b56\u6d4b\u8bd5\u901a\u8fc7\uff0c'
             +  '\u5ef6\u8fdf ' + d.decision.ms + 'ms</div>';
      } else if(d.decision.error){
        html += '<div style="color:var(--warn);font-size:11px;margin-top:6px">'
             +  String(d.decision.error).replace(/</g,'&lt;') + '</div>';
      }
    }
    html += '</div>';
    box.innerHTML = html;
  }catch(e){
    box.innerHTML = '<div class="hint" style="color:var(--err)">'
      + e.message + '</div>';
  }
}

function toggleEmb(){
  const p = $('e_provider').value;
  const needRemote = (p === 'remote' || p === 'auto');
  const box = $('embRemoteBox');
  if(box) box.style.display = needRemote ? 'block' : 'none';
  const dim = $('e_dim');
  if(dim) dim.disabled = (p === 'local');
}

async function probeEmb(){
  const box = $('embStatus');
  box.innerHTML = '<div class="hint">探测中…</div>';
  try{
    const r = await fetch('/admin/embedding/probe');
    const d = await r.json();
    let html = '';
    const okL = d.local && d.local.available;
    const okR = d.remote && d.remote.available;

    html += '<div style="font-size:12px;line-height:1.8">';
    html += '<span class="badge ' + (okL?'badge-ok':'badge-no') + '">'
         +  (okL?'✓ 本地可用':'✗ 本地不可用') + '</span>';
    if(d.local && d.local.modelDir)
      html += '<span style="color:var(--fg-dim);font-size:11px;margin-left:6px">'
           +  d.local.modelDir + '</span>';
    html += '<br>';

    html += '<span class="badge ' + (okR?'badge-ok':'badge-no') + '">'
         +  (okR?'✓ 外部可用':'✗ 外部不可用') + '</span>';
    if(d.remote && d.remote.dim)
      html += '<span style="color:var(--fg-dim);font-size:11px;margin-left:6px">'
           +  '维度 ' + d.remote.dim + '</span>';
    if(d.remote && d.remote.error)
      html += '<div style="color:var(--warn);font-size:11px;margin:4px 0 0 0">'
           +  d.remote.error.replace(/</g,'&lt;') + '</div>';
    html += '<br>';

    html += '<b>实际生效：' + (d.effective || 'none') + '</b>';
    if(d.error)
      html += '<div style="color:var(--err);font-size:11px">'
           +  d.error.replace(/</g,'&lt;') + '</div>';
    html += '</div>';
    box.innerHTML = html;
  }catch(e){
    box.innerHTML = '<div class="hint" style="color:var(--err)">探测失败: '
      + e.message + '</div>';
  }
}

function toggleSys(){
  const m=$('g_sysmode').value;
  $('g_sysprompt').disabled = (m!=='replace');
  $('g_syskeep').disabled = (m!=='extract');
}
function toggleHmode(){
  const m=$('g_hmode').value;
  $('g_hkeep').disabled = (m==='full');
}
function genSk(){
  const chars='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
  let s='sk-gb-';
  const arr=new Uint8Array(32);
  crypto.getRandomValues(arr);
  for(const b of arr) s+=chars[b%chars.length];
  $('p_sk').value=s;
  $('msg').className='ok';
  $('msg').textContent='已生成密钥，记得点「保存配置」后复制到客户端 apiKey';
}
async function load(){
  const r = await fetch('/admin/config');
  const c = await r.json();
  const g = c.governance||{}, sc=c.scoring||{}, wk=c.working||{};

  const px = c.proxy||{};
  $('p_host').value = px.host||'127.0.0.1';
  $('p_port').value = px.port||8788;
  $('p_sk').value = px.sk||'';
  $('p_requiresk').value = px.requireSk?'1':'0';

  $('s_url').value=sc.url||''; $('s_sk').value=sc.sk||'';
  $('s_model').value=sc.model||'';
  $('s_chunk').value=sc.maxPerChunk||25;
  $('s_conc').value=sc.concurrency||6;
  $('s_thr').value=sc.threshold||80;

  $('w_url').value=wk.url||''; $('w_sk').value=wk.sk||'';
  $('w_model').value=wk.model||'';

  // 评分后端
  const sc0 = c.scoring || {};
  if($('s_backend')) $('s_backend').value = sc0.backend || 'openai';
  if($('s_rbackend')) $('s_rbackend').value = sc0.recordsBackend || '';
  // 阈值按后端分别填入
  var tbb = sc0.thresholdByBackend || {};
  var be0 = sc0.backend || 'openai';
  if($('s_thr')){
    $('s_thr').value = (tbb.openai != null)
      ? tbb.openai : (be0 === 'openai' && sc0.threshold != null ? sc0.threshold : 80);
  }
  if($('s_thr2')){
    $('s_thr2').value = (tbb.laya != null)
      ? tbb.laya : (be0 === 'laya' && sc0.threshold != null ? sc0.threshold : 30);
  }
  toggleScoringBackend();

  const ly = (c.governance || {}).laya || {};
  if($('ly_url')) $('ly_url').value = ly.url || '';
  if($('ly_fallback')) $('ly_fallback').value = ly.fallbackUrl || '';
  if($('ly_sk')) $('ly_sk').value = ly.sk || '';
  if($('ly_timeout')) $('ly_timeout').value = ly.timeoutSec || 30;
  if($('ly_enabled')) $('ly_enabled').value = (ly.enabled === false) ? '0' : '1';
  // 部署参数
  const dp = ly.deploy || {};
  if($('dp_repo')) $('dp_repo').value = dp.repo || 'https://github.com/aspnmy/laya-cpu-docker.git';
  if($('dp_dir')) $('dp_dir').value = dp.dir || 'laya-cpu-docker';
  if($('dp_image')) $('dp_image').value = dp.image || 'ghcr.io/aspnmy/laya-cpu:0.4.31-165';
  if($('dp_port')) $('dp_port').value = dp.port || 58181;
  if($('dp_maxloaded')) $('dp_maxloaded').value = dp.maxLoaded || 3;
  if($('dp_threads')) $('dp_threads').value = dp.threads || 8;
  if($('dp_mem')) $('dp_mem').value = dp.memory || '8g';
  if($('dp_mount')) $('dp_mount').value = dp.mount || '';
  if($('dp_models')) $('dp_models').value = dp.models || 'english,multilingual,typed-decisions';

  const em = c.embedding || {};
  $('e_provider').value = em.provider || 'local';
  $('e_dim').value = em.dim || 1024;
  $('e_dir').value = em.modelDir || '';
  $('e_url').value = em.url || '';
  $('e_sk').value = em.sk || '';
  $('e_model').value = em.model || '';
  toggleEmb();

  $('g_sysmode').value=g.systemMode||'replace';
  $('g_sysprompt').value=g.systemPrompt||'';
  $('g_syskeep').value=(g.systemExtractKeep||[]).join(',');

  $('g_hmode').value=g.historyMode||'diff';
  $('g_hauto').value=(g.historyAutoSwitch!==false)?'1':'0';
  $('g_hthr').value=g.historyTokenThreshold||20000;
  $('g_hkeep').value=g.recentKeep||8;
  $('g_hbiz').value=JSON.stringify(g.historyModeByBiz||{});

  $('g_preset').value=g.preset||'all';
  $('g_tools').value=g.toolsMode||'summary';
  $('g_prompt').value=g.promptMode||'clean';
  $('g_ttl').value=g.cacheTtlSec||3600;
  $('g_henable').value=(g.historyEnabled!==false)?'1':'0';
  $('g_hmin').value=g.historyMinUnits||8000;
  $('g_dttl').value=g.ttlSec||604800;
  $('g_dmax').value=g.maxLifetimeSec||2592000;

  toggleSys(); toggleHmode();
  loadEnv();
  loadEndpoint();
  loadPaths();
  loadDeps();
  loadRuntime();

  // 恢复上次访问的 tab（成本页才拉数据）
  let tab = 'settings';
  try{ tab = localStorage.getItem('glassbox-tab') || 'settings'; }catch(e){}
  switchTab(tab);
}
async function save(){
  let biz={};
  try{ biz=JSON.parse($('g_hbiz').value||'{}') }catch(e){
    $('msg').className='err'; $('msg').textContent='业务主题覆盖不是合法 JSON'; return;
  }
  const body={
    proxy:{host:$('p_host').value,port:+$('p_port').value,
      sk:$('p_sk').value,requireSk:$('p_requiresk').value==='1'},
    scoring:(function(){
      // 两个后端的阈值分别保存，切换后端时保留各自的值
      // 当前后端用面板填的值（面板填 30 就按 30 跑）
      var be = ($('s_backend')||{}).value || 'openai';
      var vO = ($('s_thr')||{}).value;
      var vL = ($('s_thr2')||{}).value;
      var num = function(v, d){
        var n = parseInt(v, 10);
        return isNaN(n) ? d : n;
      };
      var tO = num(vO, 80);
      var tL = num(vL, 30);
      return {
        backend: be,
        recordsBackend: ($('s_rbackend')||{}).value || '',
        threshold: (be === 'laya') ? tL : tO,
        thresholdByBackend: {openai: tO, laya: tL},
        url: ($('s_url')||{}).value || '',
        sk: ($('s_sk')||{}).value || '',
        model: ($('s_model')||{}).value || '',
        maxPerChunk: num(($('s_chunk')||{}).value, 25),
        concurrency: num(($('s_conc')||{}).value, 6)
      };
    })(),
    working:{url:$('w_url').value,sk:$('w_sk').value,model:$('w_model').value},
    embedding:{provider:$('e_provider').value,dim:+$('e_dim').value,
      modelDir:$('e_dir').value,url:$('e_url').value,
      sk:$('e_sk').value,model:$('e_model').value},
    governance:{
      systemMode:$('g_sysmode').value,
      systemPrompt:$('g_sysprompt').value,
      systemExtractKeep:$('g_syskeep').value.split(',').map(s=>s.trim()).filter(Boolean),
      historyMode:$('g_hmode').value,
      historyAutoSwitch:$('g_hauto').value==='1',
      historyTokenThreshold:+$('g_hthr').value,
      recentKeep:+$('g_hkeep').value,
      historyModeByBiz:biz,
      laya:{enabled:(($('ly_enabled')||{}).value||'1')==='1',
            url:($('ly_url')||{}).value || '',
            fallbackUrl:($('ly_fallback')||{}).value || '',
            sk:($('ly_sk')||{}).value || '',
            timeoutSec:+((($('ly_timeout')||{}).value)||30),
            deploy:{repo:(($('dp_repo')||{}).value)||'',
                    dir:(($('dp_dir')||{}).value)||'',
                    image:(($('dp_image')||{}).value)||'',
                    port:+((($('dp_port')||{}).value)||58181),
                    maxLoaded:+((($('dp_maxloaded')||{}).value)||3),
                    threads:+((($('dp_threads')||{}).value)||8),
                    memory:(($('dp_mem')||{}).value)||'8g',
                    mount:(($('dp_mount')||{}).value)||'',
                    models:(($('dp_models')||{}).value)||''}},
      preset:$('g_preset').value,
      toolsMode:$('g_tools').value,
      promptMode:$('g_prompt').value,
      cacheTtlSec:+$('g_ttl').value,
      historyEnabled:$('g_henable').value==='1',
      historyMinUnits:+$('g_hmin').value,
      ttlSec:+$('g_dttl').value,
      maxLifetimeSec:+$('g_dmax').value
    }
  };
  const r=await fetch('/admin/config',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json();
  const m=$('msg');

  if(!d.ok){
    m.className='err';
    m.textContent='保存失败：'+JSON.stringify(d.error);
    return;
  }

  m.className='ok';
  m.textContent='配置已保存 → '+d.path;
  loadEndpoint();          // 刷新接入信息卡片

  // host/port 变更 → 提示重启
  if(d.needRestart){
    showRestartDialog(d.restartReason, body.proxy);
  }
}

// ── 重启确认框 ──
function showRestartDialog(reason, proxyCfg){
  const dlg=$('restartDlg');
  $('restartReason').textContent = reason || '配置变更需要重启才能生效';
  const host = proxyCfg.host==='0.0.0.0' ? location.hostname : proxyCfg.host;
  $('restartTarget').textContent = 'http://'+host+':'+proxyCfg.port+'/admin';
  dlg.style.display='flex';
}

function closeRestartDialog(){
  $('restartDlg').style.display='none';
}

async function doRestart(){
  const btn=$('restartBtn');
  btn.disabled=true;
  btn.textContent='重启中…';
  $('restartStatus').textContent='正在拉起新进程，请稍候…';

  try{
    const r=await fetch('/admin/restart',{method:'POST',
      headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(d.ok){
      $('restartStatus').textContent=
        '重启指令已发出。3 秒后自动刷新…';
      const target=d.host==='0.0.0.0'
        ? 'http://'+location.hostname+':'+d.port+'/admin'
        : 'http://'+d.host+':'+d.port+'/admin';
      setTimeout(()=>{ location.href = target; }, 3000);
    } else {
      $('restartStatus').textContent='重启失败：'+(d.error||'未知');
      btn.disabled=false; btn.textContent='确认重启';
    }
  }catch(e){
    // 进程被杀导致连接中断，属于正常现象
    $('restartStatus').textContent='进程已退出，3 秒后自动刷新…';
    setTimeout(()=>{ location.reload(); }, 3000);
  }
}
load();


// ══════════ Chat 工具定义（内嵌客户端自己提供）══════════
// 不放后端下发：Chat UI 要能独立工作，工具能力属于客户端自身

// ══════════ 自更新工具（AI 改自己代码的唯一通道）══════════
var SELF_TOOLS = [
  {type:'function', function:{
    name:'self_stage',
    description:'把新代码写入副本（不改线上）。修改本项目源码的第一步。' +
                '源码禁止 fs_write 直接改，必须走 stage→verify→apply。',
    parameters:{type:'object', properties:{
      path:{type:'string', description:'项目内相对路径，如 server/main.py'},
      content:{type:'string', description:'完整新内容'}
    }, required:['path','content']}
  }},
  {type:'function', function:{
    name:'self_verify',
    description:'校验已暂存副本：Python 语法 + import 测试。不通过则线上零影响。',
    parameters:{type:'object', properties:{}}
  }},
  {type:'function', function:{
    name:'self_apply',
    description:'应用暂存改动：备份→原子替换→重启→健康检查。' +
                '失败自动回滚。这是让改动生效的唯一方式。',
    parameters:{type:'object', properties:{
      restart:{type:'boolean', description:'是否重启服务，默认 true'},
      wait:{type:'integer', description:'健康检查等待秒数，默认 45'}
    }}
  }},
  {type:'function', function:{
    name:'self_rollback',
    description:'回滚到指定备份版本（默认最新）并重启。',
    parameters:{type:'object', properties:{
      version:{type:'string', description:'备份版本号'}
    }}
  }},
  {type:'function', function:{
    name:'self_status',
    description:'查看自更新状态：待应用副本、历史备份、服务健康。',
    parameters:{type:'object', properties:{}}
  }}
];

var CHAT_TOOLS = [
  {type:'function', function:{
    name:'fs_read',
    description:'读取文本文件，返回带行号的文本。路径可相对工作区。',
    parameters:{type:'object', properties:{
      path:{type:'string', description:'文件路径'},
      offset:{type:'integer', description:'起始行号，从 1 开始'},
      limit:{type:'integer', description:'最多读多少行'}
    }, required:['path']}
  }},
  {type:'function', function:{
    name:'fs_write',
    description:'创建或完全覆盖文本文件。父目录自动创建。',
    parameters:{type:'object', properties:{
      path:{type:'string', description:'文件路径'},
      content:{type:'string', description:'完整内容'}
    }, required:['path','content']}
  }},
  {type:'function', function:{
    name:'fs_edit',
    description:'把文件中一段文本替换成另一段。匹配必须唯一，否则报错。',
    parameters:{type:'object', properties:{
      path:{type:'string', description:'文件路径'},
      old:{type:'string', description:'被替换的原文'},
      new:{type:'string', description:'替换后的内容'},
      all:{type:'boolean', description:'是否替换所有匹配'}
    }, required:['path','old','new']}
  }},
  {type:'function', function:{
    name:'fs_glob',
    description:'按通配符查找文件，如 **/*.py 或 *.md。返回路径列表。',
    parameters:{type:'object', properties:{
      pattern:{type:'string', description:'通配模式，支持 ** 递归'},
      base:{type:'string', description:'起始目录，默认工作区'}
    }, required:['pattern']}
  }},
  {type:'function', function:{
    name:'fs_grep',
    description:'按正则搜索文件内容，返回 文件:行号:内容。',
    parameters:{type:'object', properties:{
      pattern:{type:'string', description:'正则表达式'},
      path:{type:'string', description:'搜索目录，默认工作区'},
      include:{type:'string', description:'文件名过滤，如 *.py'},
      ignore_case:{type:'boolean'}
    }, required:['pattern']}
  }},
  {type:'function', function:{
    name:'fs_list',
    description:'列出目录内容（名称/类型/大小/修改时间）。',
    parameters:{type:'object', properties:{
      path:{type:'string', description:'目录路径，默认工作区'}
    }}
  }},
  {type:'function', function:{
    name:'exec',
    description:'执行一条 shell 命令，返回 stdout/stderr/退出码。' +
                '普通模式限工作区内且禁装包；专家模式可在任意目录执行。',
    parameters:{type:'object', properties:{
      command:{type:'string', description:'要执行的命令'},
      cwd:{type:'string', description:'工作目录'},
      timeout:{type:'integer', description:'超时秒数，默认 60'}
    }, required:['command']}
  }}
];


// ══════════ 工具吸收机制 ══════════
// 原理：网关只提供「目录」（名字 + 摘要 + 参数名），没有工具本体。
// 客户端拿到目录后，如果自己没实现，就按 schema 自己构建一个，
// 注册进本地执行表 —— 这叫「吸收」。
//
// 这样即使网关没有 tool 接口、或换成别人的网关，
// ChatUI 依然能用自己内置的这 7 个工具工作。

// 本地执行表：name → {fn, schema}
var CHAT_EXEC = {};

// 注册内置工具（本体）
function registerBuiltin(name, fn, schema){
  CHAT_EXEC[name] = {fn: fn, schema: schema, origin: 'builtin'};
}

// 从网关目录吸收一个工具（本体是本地实现，schema 来自目录）
function absorbTool(meta){
  var n = meta && meta.name;
  if(!n || CHAT_EXEC[n]) return false;      // 已有则不覆盖
  // 只吸收本地能实现的
  var impl = BUILTIN_IMPL[n];
  if(!impl) return false;
  CHAT_EXEC[n] = {
    fn: impl,
    schema: {
      type: 'function',
      function: {
        name: n,
        description: meta.description || '',
        parameters: meta.parameters || {type:'object',properties:{}}
      }
    },
    origin: 'absorbed'
  };
  return true;
}

// 本地能实现的工具本体（真正干活的代码）
var BUILTIN_IMPL = {
  fs_read:  function(a){ return toolExec('fs_read', a); },
  fs_write: function(a){ return toolExec('fs_write', a); },
  fs_edit:  function(a){ return toolExec('fs_edit', a); },
  fs_glob:  function(a){ return toolExec('fs_glob', a); },
  fs_grep:  function(a){ return toolExec('fs_grep', a); },
  fs_list:  function(a){ return toolExec('fs_list', a); },
  exec:     function(a){ return toolExec('exec', a); },
  self_stage:    function(a){ return toolExec('self_stage', a); },
  self_verify:   function(a){ return toolExec('self_verify', a); },
  self_apply:    function(a){ return toolExec('self_apply', a); },
  self_rollback: function(a){ return toolExec('self_rollback', a); },
  self_status:   function(a){ return toolExec('self_status', a); },
};

// 初始化：注册全部内置
function initTools(){
  CHAT_TOOLS.forEach(function(t){
    var n = t.function.name;
    if(BUILTIN_IMPL[n]) registerBuiltin(n, BUILTIN_IMPL[n], t);
  });
  SELF_TOOLS.forEach(function(t){
    var n = t.function.name;
    if(BUILTIN_IMPL[n]) registerBuiltin(n, BUILTIN_IMPL[n], t);
  });
}

// 当前可用的工具 schema 列表（发给模型）
function activeToolSchemas(){
  var out = [];
  Object.keys(CHAT_EXEC).forEach(function(n){
    out.push(CHAT_EXEC[n].schema);
  });
  return out;
}

// 执行一个工具调用（统一入口，权限与安全在服务端）
async function toolExec(name, args, sessionId){
  var r = await fetch('/admin/tool/exec', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name: name, args: args || {},
      session_id: sessionId || CHAT.cur
    })
  });
  return await r.json();
}

// 是否让服务端 forward 代执行核心工具（推荐 true，享受治理）
// false 时由前端逐个调 /admin/tool/exec（纯前端回环）
var CHAT_SERVER_EXEC = true;
var CHAT_MAX_ROUNDS = 6;

// ══════════ 对话调试 ══════════
var CHAT = {
  sessions: [],       // [{id, title, messages:[{role,content,stats}]}]
  cur: null,
  abort: null,
  busy: false,
};

var CHAT_STORE = 'glassbox-chat-sessions';

function chatLoad(){
  try{
    var raw = localStorage.getItem(CHAT_STORE);
    if(raw) CHAT.sessions = JSON.parse(raw) || [];
  }catch(e){ CHAT.sessions = []; }
  if(!CHAT.sessions.length){ chatNewSession(true); }
  else{
    CHAT.cur = CHAT.sessions[0].id;
    chatRenderSessions();
    chatRender();
  }
}

function chatSave(){
  try{
    // 只存最近 20 个会话，避免撑爆 localStorage
    if(CHAT.sessions.length > 20) CHAT.sessions = CHAT.sessions.slice(0, 20);
    localStorage.setItem(CHAT_STORE, JSON.stringify(CHAT.sessions));
  }catch(e){}
}

function chatCurSession(){
  return CHAT.sessions.find(function(s){ return s.id === CHAT.cur; }) || null;
}

function chatNewSession(silent){
  // 会话 ID 用时间戳+随机，保证唯一且可读
  var id = 'chat-' + Date.now().toString(36)
    + '-' + Math.random().toString(36).slice(2, 6);
  CHAT.sessions.unshift({id: id, title: '\u65b0\u4f1a\u8bdd', messages: []});
  CHAT.cur = id;
  chatSave();
  chatRenderSessions();
  chatRender();
  if(!silent) setTimeout(function(){ $('chat_input').focus(); }, 60);
}

function chatSwitchSession(id){
  CHAT.cur = id;
  chatRender();
}

function chatDeleteSession(id){
  var i = CHAT.sessions.findIndex(function(s){ return s.id === id; });
  if(i < 0) return;
  CHAT.sessions.splice(i, 1);
  if(!CHAT.sessions.length) chatNewSession(true);
  else{
    if(CHAT.cur === id) CHAT.cur = CHAT.sessions[0].id;
    chatSave(); chatRenderSessions(); chatRender();
  }
}

function chatClear(){
  var s = chatCurSession();
  if(!s) return;
  if(!confirm('\u6e05\u7a7a\u5f53\u524d\u4f1a\u8bdd\u7684\u5168\u90e8\u6d88\u606f\uff1f')) return;
  s.messages = [];
  s.title = '\u65b0\u4f1a\u8bdd';
  chatSave(); chatRenderSessions(); chatRender();
}

function chatRenderSessions(){
  var sel = $('chat_sess');
  if(!sel) return;
  sel.innerHTML = '';
  CHAT.sessions.forEach(function(s){
    var o = document.createElement('option');
    o.value = s.id;
    o.textContent = (s.title || '\u65b0\u4f1a\u8bdd') +
      ' (' + s.messages.length + ')';
    sel.appendChild(o);
  });
  sel.value = CHAT.cur;
}

function escHtml(t){
  return String(t || '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function chatRender(){
  var box = $('chatBox');
  if(!box) return;
  var s = chatCurSession();
  if(!s || !s.messages.length){
    box.innerHTML = '<div class="chat-empty">'
      + '<b>\u5bf9\u8bdd\u8c03\u8bd5</b><br>'
      + '\u53d1\u4e00\u6761\u6d88\u606f\uff0c\u770b\u6cbb\u7406\u524d\u540e\u7684 token \u5bf9\u6bd4<br>'
      + '<span style="font-size:11px">\u6cbb\u7406\u751f\u6548\u65f6 prompt_tokens \u4f1a\u663e\u8457\u4e0b\u964d</span>'
      + '</div>';
    return;
  }

  var html = '';
  s.messages.forEach(function(m, idx){
    var isUser = (m.role === 'user');
    var av = isUser ? '\ud83d\udc64' : '\ud83e\udd16';
    var cls = 'msg' + (isUser ? ' msg-user' : '');
    if(m.streaming) cls += ' msg-streaming';

    html += '<div class="' + cls + '" data-idx="' + idx + '">';
    html += '<div class="msg-avatar">' + av + '</div>';
    html += '<div class="msg-body">';
    html += '<div class="msg-meta">' + (isUser ? '\u4f60' : '\u5de5\u4f5c\u6a21\u578b')
         + (m.model ? ' \u00b7 ' + escHtml(m.model) : '') + '</div>';
    html += '<div class="msg-content">' + escHtml(m.content) + '</div>';

    if(m.stats){
      var st = m.stats;
      html += '<div class="msg-stats">';
      if(st.prompt_tokens != null){
        html += 'prompt ' + st.prompt_tokens;
      }
      if(st.completion_tokens != null){
        html += ' \u00b7 completion ' + st.completion_tokens;
      }
      if(st.governed){
        html += ' \u00b7 <span class="bad">\u5df2\u6cbb\u7406</span>';
      }
      html += '</div>';
    }
    html += '</div></div>';
  });
  box.innerHTML = html;
  box.scrollTop = box.scrollHeight;
}

function chatSetBusy(b){
  CHAT.busy = b;
  var sb = $('chatSendBtn'), tb = $('chatStopBtn');
  if(sb) sb.style.display = b ? 'none' : 'inline-block';
  if(tb) tb.style.display = b ? 'inline-block' : 'none';
}

function chatStop(){
  if(CHAT.abort){ try{ CHAT.abort.abort(); }catch(e){} }
  CHAT.abort = null;
  chatSetBusy(false);
}

async function chatSend(){
  if(CHAT.busy) return;
  var input = $('chat_input');
  var text = (input.value || '').trim();
  if(!text) return;

  var s = chatCurSession();
  if(!s) return;

  // 确保工具已注册
  initTools();

  s.messages.push({role: 'user', content: text});
  if(s.title === '\u65b0\u4f1a\u8bdd'){
    s.title = text.slice(0, 18) + (text.length > 18 ? '\u2026' : '');
  }
  input.value = '';
  chatSave(); chatRenderSessions(); chatRender();

  chatSetBusy(true);
  var t0 = Date.now();

  try{
    await chatLoop(s, t0);
  }catch(e){
    var last = s.messages[s.messages.length - 1];
    if(last && last.role === 'assistant'){
      last.streaming = false;
      if(e.name === 'AbortError') last.content += '\n\n[\u5df2\u4e2d\u6b62]';
      else last.content = last.content || ('\u5f02\u5e38: ' + e.message);
    }
    chatRender();
  }finally{
    CHAT.abort = null;
    chatSetBusy(false);
    chatSave();
  }
}

// ══════════ 工具回环（客户端自己驱动）══════════
// 会话起点是 ChatUI，所以终点也在 ChatUI，执行者也是 ChatUI。
// 服务端只做治理；tool_calls 全部回到这里，由本地执行表分发。
async function chatLoop(s, t0){
  var model = ($('chat_model').value || '').trim();
  var maxTok = parseInt(($('chat_max').value || '2000'), 10) || 2000;

  for(var round = 1; round <= CHAT_MAX_ROUNDS; round++){
    // 组装请求：只带对话消息（工具调用结果已在里面）
    var msgs = s.messages
      .filter(function(m){
        return !m.streaming && (m.content || m.tool_calls);
      })
      .map(function(m){
        var o = {role: m.role, content: m.content || ''};
        if(m.tool_calls) o.tool_calls = m.tool_calls;
        if(m.tool_call_id){
          o.tool_call_id = m.tool_call_id;
          delete o.tool_calls;
        }
        return o;
      });

    var body = {
      messages: msgs,
      tools: activeToolSchemas(),
      max_tokens: maxTok,
      stream: true,
      stream_options: {include_usage: true}
    };
    if(model) body.model = model;

    // 占位助手消息
    var ai = {role: 'assistant', content: '', streaming: true,
              stats: null, tool_calls: null};
    s.messages.push(ai);
    chatRender();

    CHAT.abort = new AbortController();
    var r;
    try{
      r = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-GlassBox-Session': CHAT.cur,
          'X-GlassBox-Client': 'glassbox-chat-ui',
          // ★ 声明客户端自执行：服务端不要抢 tool_calls
          'X-GlassBox-Client-Exec': '1'
        },
        body: JSON.stringify(body),
        signal: CHAT.abort.signal
      });
    }catch(e){
      ai.streaming = false;
      ai.content = (e.name === 'AbortError') ? '[\u5df2\u4e2d\u6b62]'
                                             : ('\u8bf7\u6c42\u5931\u8d25: ' + e.message);
      chatRender();
      return;
    }

    if(!r.ok){
      var et = await r.text();
      ai.streaming = false;
      ai.content = '\u8bf7\u6c42\u5931\u8d25 (' + r.status + '):\n' + et.slice(0, 500);
      chatRender();
      return;
    }

    // ── 解析流 ──
    var reader = r.body.getReader();
    var dec = new TextDecoder();
    var buf = '';
    var usage = null;
    var finish = null;
    var tcBuf = {};        // index → {id, name, args}

    while(true){
      var ch;
      try{ ch = await reader.read(); }catch(e){ break; }
      if(ch.done) break;
      buf += dec.decode(ch.value, {stream: true});
      var ls = buf.split('\n');
      buf = ls.pop();

      for(var i = 0; i < ls.length; i++){
        var ln = ls[i].trim();
        if(!ln || ln.indexOf('data:') !== 0) continue;
        var pl = ln.slice(5).trim();
        if(pl === '[DONE]') continue;
        var ev;
        try{ ev = JSON.parse(pl); }catch(e){ continue; }

        var c0 = (ev.choices || [])[0] || {};
        var d0 = c0.delta || {};
        if(d0.content){
          ai.content += d0.content;
          if(ai.content.length % 12 === 0) chatRender();
        }
        // 累积 tool_calls（流式分片）
        if(d0.tool_calls){
          d0.tool_calls.forEach(function(tc){
            var ix = tc.index != null ? tc.index : 0;
            if(!tcBuf[ix]) tcBuf[ix] = {id:'', name:'', args:''};
            if(tc.id) tcBuf[ix].id = tc.id;
            if(tc.function){
              if(tc.function.name) tcBuf[ix].name += tc.function.name;
              if(tc.function.arguments) tcBuf[ix].args += tc.function.arguments;
            }
          });
        }
        if(c0.finish_reason) finish = c0.finish_reason;
        if(ev.usage) usage = ev.usage;
      }
    }

    ai.streaming = false;
    if(usage){
      ai.stats = {
        prompt_tokens: usage.prompt_tokens,
        completion_tokens: usage.completion_tokens,
        governed: true
      };
    }

    var tcs = Object.keys(tcBuf).map(function(k){
      var v = tcBuf[k];
      return {id: v.id || ('call_' + k), name: v.name,
              args: v.args, index: k};
    }).filter(function(t){ return t.name; });

    // 没有工具调用 → 结束
    if(!tcs.length){
      chatRender();
      var stat = $('chatStat');
      if(stat){
        stat.textContent = '\u5b8c\u6210 \u00b7 '
          + ((Date.now() - t0)/1000).toFixed(1) + 's'
          + (usage ? ' \u00b7 prompt ' + usage.prompt_tokens
                   + ' / completion ' + usage.completion_tokens : '');
      }
      return;
    }

    // ── 执行工具（ChatUI 自己执行，服务端只提供执行端点）──
    ai.tool_calls = tcs.map(function(t){
      return {id: t.id, type: 'function',
              function: {name: t.name, arguments: t.args || '{}'}};
    });
    chatRender();

    for(var k = 0; k < tcs.length; k++){
      var tc = tcs[k];
      var args = {};
      try{ args = JSON.parse(tc.args || '{}'); }catch(e){ args = {}; }

      // 显示「正在调用」
      var note = {role: 'tool', content: '', tool_call_id: tc.id,
                  streaming: true, toolName: tc.name};
      s.messages.push(note);
      chatRender();

      var res;
      try{
        var exec = CHAT_EXEC[tc.name];
        if(!exec){
          res = {ok: false, result: {error:
            '\u672c\u5730\u672a\u6ce8\u518c\u8be5\u5de5\u5177: ' + tc.name}};
        }else{
          res = await exec.fn(args);
        }
      }catch(e){
        res = {ok: false, result: {error: e.message}};
      }

      // 回填结果
      note.streaming = false;
      note.content = JSON.stringify(res.result || res).slice(0, 8000);
      note.toolOk = !!res.ok;
      note.toolMs = res.ms;
      chatRender();
    }

    // 继续下一轮（模型看到工具结果）
    if(round === CHAT_MAX_ROUNDS){
      s.messages.push({role: 'system',
        content: '\u5de5\u5177\u8c03\u7528\u5df2\u8fbe\u4e0a\u9650\uff0c'
               + '\u8bf7\u7acb\u5373\u57fa\u4e8e\u73b0\u6709\u4fe1\u606f'
               + '\u7ed9\u51fa\u5b8c\u6574\u56de\u7b54\u3002'});
    }
  }
}

document.addEventListener('DOMContentLoaded', function(){
  var ta = $('chat_input');
  if(ta){
    ta.addEventListener('keydown', function(e){
      if((e.ctrlKey || e.metaKey) && e.key === 'Enter'){
        e.preventDefault();
        chatSend();
      }
    });
  }

  // 侧边栏高亮必须与当前显示的页一致。
  // HTML 里默认给「设置」写死了 class="active"，
  // 若用户上次停在别处或刷新时状态不一致，就会出现
  // 「内容是这个页、高亮在设置」的错位。
  // 所以启动时统一按当前 active 的 pane 反向同步一次。
  var activePane = document.querySelector('.tab-pane.active');
  var cur = activePane ? activePane.id.replace(/^pane/, '').toLowerCase() : '';
  if(cur){
    document.querySelectorAll('.side-item[data-tab]').forEach(function(b){
      b.classList.toggle('active', b.dataset.tab === cur);
    });
  }
  // 再按上次浏览恢复（若与默认不同）
  try{ restoreTab(); }catch(e){}
});
