// WKWebView can expose its native bridge only on the top-level dashboard.
type Command = 'enable_ble'|'mobile_host'|'device_start'|'device_stop'|'device_publish'|'device_sample'|'host_session'|'close_host'|'local_vnc'|'start_ros'|'stop_ros';
type NativeWindow = Window & {__TAURI_INTERNALS__?:{invoke<T>(cmd:Command,args?:Record<string,unknown>):Promise<T>}};
function bridge(){return (window.parent as NativeWindow).__TAURI_INTERNALS__;}
export function isTauri(){return Boolean(bridge());}
export function invoke<T>(cmd:Command,args?:Record<string,unknown>):Promise<T>{
  return bridge()?.invoke<T>(cmd,args) ?? Promise.reject(Error('Open the desktop app to use the native runtime.'));
}
