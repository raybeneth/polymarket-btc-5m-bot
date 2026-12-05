(() => {
  const element = id => document.getElementById(id);
  const dialog = element('aiDialog');
  const labels = {queued: '等待分析', running: '正在分析', completed: '报告已生成', failed: '分析失败'};
  async function refresh() {
    try {
      const response = await fetch('/api/ai/status', {cache: 'no-store'});
      if (!response.ok) throw new Error('分析状态读取失败');
      const data = await response.json();
      const latest = data.reports[0];
      const completed = data.reports.find(report => report.status === 'completed');
      element('aiStatus').textContent = `${data.enabled ? '自动分析已开启' : '自动分析未开启'} · 日净亏损阈值 $${data.threshold}` +
        (latest ? ` · ${latest.day} UTC · ${labels[latest.status] || latest.status}` : ' · 尚未生成报告');
      element('aiReport').value = completed ? completed.report :
        (latest?.error || '后台会自动读取交易数据，达到亏损阈值后生成报告，无需选择数据或手动启动。');
      element('aiCopy').disabled = !completed;
      element('aiMessage').textContent = latest && completed && latest.day !== completed.day ?
        `当前显示最近完成的报告（${completed.day} UTC），最新分析状态见上方。` : '';
    } catch (error) { element('aiMessage').textContent = error.message; }
  }
  function bind(id, callback) {
    element(id).addEventListener('click', async () => {
      element(id).disabled = true;
      try { await callback(); } catch (error) { element('aiMessage').textContent = error.message; }
      finally { element(id).disabled = false; }
    });
  }
  bind('aiCopy', async () => {
    const report = element('aiReport');
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(report.value);
    else { report.focus(); report.select(); if (!document.execCommand('copy')) throw new Error('请选中报告后按 Ctrl+C 复制'); }
    element('aiMessage').textContent = '报告已复制。';
  });
  element('aiOpen').addEventListener('click', () => {
    dialog.showModal();
    refresh();
  });
  element('aiClose').addEventListener('click', () => dialog.close());
  let backdropPointer = false;
  function outsideDialog(event) {
    const bounds = dialog.getBoundingClientRect();
    return event.clientX < bounds.left || event.clientX > bounds.right ||
      event.clientY < bounds.top || event.clientY > bounds.bottom;
  }
  dialog.addEventListener('pointerdown', event => { backdropPointer = outsideDialog(event); });
  dialog.addEventListener('click', event => {
    if (backdropPointer && outsideDialog(event)) dialog.close();
    backdropPointer = false;
  });
  dialog.addEventListener('close', () => element('aiOpen').focus());
  setInterval(() => { if (dialog.open) refresh(); }, 15000);
})();
