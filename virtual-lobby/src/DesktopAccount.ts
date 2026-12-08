export const by = <T extends HTMLElement=HTMLElement>(id:string) => document.getElementById(id) as T;
export const mode = () => by<HTMLSelectElement>('lobby-type').value;
const destinations:Record<string,string> = {
  prod:import.meta.env.VITE_PROD_API_URL || 'https://34.42.43.54.sslip.io',
  dev:import.meta.env.VITE_DEV_API_URL || 'https://136.112.250.36.sslip.io',
  local:import.meta.env.VITE_LOCAL_API_URL || 'http://localhost:8080',
};
const developer = import.meta.env.MODE === 'studio-dev' || import.meta.env.DEV;
const envSelect=by<HTMLSelectElement>('environment');
envSelect.value=developer ? localStorage.getItem('studio-environment') || 'dev' : 'prod';
if (!(envSelect.value in destinations)) envSelect.value='dev';
export const origin=destinations[envSelect.value].replace(/\/api\/?$/,'').replace(/\/$/,'');
export const keyStore=()=> 'studio-key:'+origin+':'+mode();
export type Login={token:string;lobby:number;style:string};
let token='';
export function login():Login|undefined {
  if (!token) return;
  const id=Number(by<HTMLSelectElement>('lobbies').value);
  if (!id) throw Error('Select a lobby to host.');
  return {token,lobby:id,style:mode()};
}
export function openHost(key:string, account?:Login) {
  const ws=new WebSocket(origin.replace(/^http/,'ws')+'/api/internal/ws/lobbies?'+
    (account?'desktop=1':'api_key='+encodeURIComponent(key)));
  if(account)ws.addEventListener('open',()=>ws.send(JSON.stringify(account)),{once:true});
  return ws;
}
export function setupAccount(changeMode:()=>void) {
  const list=by<HTMLSelectElement>('lobbies'), key=by<HTMLInputElement>('lobby-key');
  by('environment-field').hidden=!developer;
  envSelect.onchange=()=>{localStorage.setItem('studio-environment',envSelect.value);location.reload();};
  by<HTMLInputElement>('api-url').value=origin;
  const oldUrl=localStorage.getItem('virtual-lobby-api-url')?.replace(/\/api\/?$/,'').replace(/\/$/,'');
  if(oldUrl===origin && !localStorage.getItem(keyStore()) && mode()==='raycast')
    key.value=localStorage.getItem('virtual-lobby-key')||'';
  else key.value=localStorage.getItem(keyStore())||'';
  by('signin').onsubmit=async event=>{
    event.preventDefault();
    const password=by<HTMLInputElement>('password');
    const form=by<HTMLFormElement>('signin'), button=form.querySelector('button')!;
    button.disabled=true;
    try {
      const response=await fetch(origin+'/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:by<HTMLInputElement>('username').value.trim(),password:password.value})});
      if(!response.ok)throw Error('Sign-in failed. Check your username and password.');
      const auth=await response.json();
      const result=await fetch(origin+'/api/desktop/lobbies',{headers:{Authorization:'Bearer '+auth.access_token}});
      if(!result.ok)throw Error('This server could not list desktop lobbies.');
      const rows=await result.json();
      list.replaceChildren(...rows.map((row:{id:number;name:string;game_style:string})=>{
        const opt=new Option(row.name,String(row.id));opt.dataset.mode=row.game_style;return opt;
      }));
      list.onchange=()=>{
        const style=list.selectedOptions[0]?.dataset.mode;
        if(style){by<HTMLSelectElement>('lobby-type').value=style;changeMode();}
      };
      token=auth.access_token;password.value='';form.hidden=true;by('account').hidden=false;by('manual').hidden=true;
      by('account-status').textContent=rows.length?'':'No desktop lobbies for this account. Create one or ask its owner for editor access.';
      if(rows.length)list.dispatchEvent(new Event('change'));
    }catch(e){by('account-status').textContent=String(e);}finally{button.disabled=false;}
  };
  by('signout').onclick=()=>location.reload();
}
