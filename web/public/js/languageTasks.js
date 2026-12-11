export const languageTask = 'task/human_language';

export function taskFeed(container, send, host = false) {
  const list = document.createElement('div');
  const status = document.createElement('p');
  status.setAttribute('role','status');
  const form = document.createElement('form');
  if (!host) {
    const input = document.createElement('input');
    input.placeholder = 'Describe a task'; input.setAttribute('aria-label',input.placeholder);
    input.maxLength = 500; input.required = true;
    const submit = document.createElement('button'); submit.textContent = 'Propose task';
    form.append(input,submit);
    form.onsubmit = event => {
      event.preventDefault();
      if (!input.value.trim()) return;
      send({type:languageTask,action:'propose',id:crypto.randomUUID(),description:input.value.trim()});
      input.value = '';
    };
  }
  container.replaceChildren(...(host ? [] : [form]), list, status);
  return function render(frame) {
    list.replaceChildren();
    status.textContent = frame.error || '';
    for (const task of frame.tasks) {
      const row = document.createElement('article'), text = document.createElement('strong'), state = document.createElement('p');
      text.textContent = task.description;
      state.textContent = ({proposed:'Assignment votes',assigned:'Assigned',confirming:'Completion votes',
                            completed:'Completed',declined:'Declined',withdrawn:'Withdrawn'})[task.phase];
      const voting = ['proposed','confirming'].includes(task.phase);
      if (voting) state.textContent += ' · '+task.approved+'/'+task.required;
      row.append(text,state);
      function button(label,action) {
        const b=document.createElement('button'); b.type='button'; b.textContent=label;
        b.onclick=()=>send({type:languageTask,action,id:task.id,revision:task.revision}); row.append(b);
      }
      if (host && task.phase==='assigned') button('Report complete','assert');
      if (!host && voting && !task.my_vote) {
        button(task.phase==='confirming'?'Confirm completion':'Approve task','approve');
        button(task.phase==='confirming'?'Still open':'Decline','reject');
      }
      if ((host || task.mine) && (voting || task.phase==='assigned')) button('Withdraw','withdraw');
      list.append(row);
    }
    if (host && !frame.tasks.length) status.textContent = frame.error || 'Waiting for tasks.';
  };
}
