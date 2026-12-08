export function sharedScreen(root, send) {
  const img=document.createElement('img');
  img.alt='Shared screen';img.style.cssText='display:block;max-width:100%;max-height:65vh;object-fit:contain';img.draggable=false;
  let allowed=false;
  root.append(img);img.hidden=true;
  function click(e,mask){
    if(!allowed||!img.naturalWidth)return;
    const rect=img.getBoundingClientRect();
    send({type:'screen_input',input:{kind:'click',x:(e.clientX-rect.left)/rect.width,y:(e.clientY-rect.top)/rect.height,mask}});
    e.preventDefault();img.focus();
  }
  img.onclick=e=>click(e,1);img.oncontextmenu=e=>click(e,4);
  img.addEventListener('wheel',e=>click(e,e.deltaY<0?8:16),{passive:false});
  const special={Enter:0xff0d,Escape:0xff1b,Backspace:0xff08,Tab:0xff09,Delete:0xffff,ArrowLeft:0xff51,ArrowUp:0xff52,ArrowRight:0xff53,ArrowDown:0xff54};
  img.onkeydown=e=>{
    if(!allowed||e.metaKey||e.ctrlKey||e.altKey)return;
    const point=Array.from(e.key).length===1?e.key.codePointAt(0):0;
    const sym=special[e.key]||(point>255?0x1000000+point:point);
    if(sym){e.preventDefault();send({type:'screen_input',input:{kind:'key',sym}});}
  };
  return msg=>{
    if(msg.type==='screen_frame' && typeof msg.data==='string' && msg.data.startsWith('data:image/jpeg;base64,')){
      img.src=msg.data;img.hidden=false;return;
    }
    allowed=msg.type==='screen_access' && msg.allowed===true;img.tabIndex=allowed?0:-1;
    if(!msg.sharing){img.removeAttribute('src');img.hidden=true;}
  };
}
