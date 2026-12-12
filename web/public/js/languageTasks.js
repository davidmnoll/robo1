export const languageTask = 'task/human_language';

export function taskFeed(container, send, host = false) {
  container.classList.add('task-feed');
  const list = document.createElement('ul');
  const history = document.createElement('details');
  const summary = document.createElement('summary');
  const closed = document.createElement('ul');
  history.append(summary, closed);
  history.hidden = true;
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  const form = document.createElement('form');
  if (!host) {
    const input = document.createElement('input');
    input.placeholder = 'Add a task'; input.setAttribute('aria-label', input.placeholder);
    input.maxLength = 500; input.required = true;
    const submit = document.createElement('button'); submit.textContent = 'Add';
    form.append(input, submit);
    form.onsubmit = event => {
      event.preventDefault();
      if (!input.value.trim()) return;
      send({type:languageTask, action:'propose', id:crypto.randomUUID(), description:input.value.trim()});
      input.value = '';
    };
  }
  container.replaceChildren(...(host ? [] : [form]), list, history, status);
  return function render(frame) {
    list.replaceChildren();
    closed.replaceChildren();
    for (const task of frame.tasks) {
      const row = document.createElement('li');
      const text = document.createElement('span');
      text.textContent = task.description;
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.checked = task.phase === 'completed';
      check.indeterminate = task.phase === 'confirming';
      const report = host && task.phase === 'assigned';
      const confirm = !host && task.phase === 'confirming' && !task.my_vote;
      check.disabled = !(report || confirm);
      function act(action) {
        send({type:languageTask, action, id:task.id, revision:task.revision});
      }
      const label = document.createElement('label');
      const verb = report ? 'Report complete' : confirm ? 'Confirm completion' : 'Completion';
      check.setAttribute('aria-label', verb + ' — ' + task.description);
      if (!check.disabled) {
        label.title = verb;
        check.onclick = event => {event.preventDefault(); act(report ? 'assert' : 'approve');};
      }
      label.append(check, text); row.append(label);
      const voting = task.phase === 'proposed' || task.phase === 'confirming';
      const terminal = ['completed','withdrawn','declined'].includes(task.phase);
      if (voting || terminal) {
        const note = document.createElement('small');
        note.textContent = voting
          ? (task.phase === 'proposed' ? 'Assignment' : 'Completion') + ' · ' + task.approved + '/' + task.required
          : {completed:'Completed', withdrawn:'Withdrawn', declined:'Declined'}[task.phase];
        row.append(note);
      }
      function button(label, action) {
        const b = document.createElement('button');
        b.type = 'button'; b.className = 'ghost'; b.textContent = label;
        b.onclick = () => act(action); row.append(b);
      }
      if (!host && voting && !task.my_vote) {
        if (task.phase === 'proposed') button('Approve', 'approve');
        button(task.phase === 'confirming' ? 'Still open' : 'Decline', 'reject');
      }
      if (!terminal && (host || task.mine)) button('Withdraw', 'withdraw');
      (terminal ? closed : list).append(row);
    }
    history.hidden = !closed.childElementCount;
    summary.textContent = 'Closed (' + closed.childElementCount + ')';
    status.textContent = frame.error || (list.childElementCount ? '' : 'No open tasks.');
  };
}
