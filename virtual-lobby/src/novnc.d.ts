declare module '@novnc/novnc' {
  export default class RFB extends EventTarget {
    constructor(target:HTMLElement,url:string,options:{credentials:{username:string,password:string};shared:boolean;wsProtocols:string[]});
    disconnect():void;
    sendKey(keysym:number,code?:string,down?:boolean):void;
    _sendMouse(x:number,y:number,mask:number):void;
    scaleViewport:boolean;
  }
}
