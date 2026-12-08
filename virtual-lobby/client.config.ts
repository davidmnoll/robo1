import {defineConfig,createServer,loadEnv} from 'vite';
import {resolve} from 'node:path';
import {readFileSync} from 'node:fs';

const studio=__dirname;
const dashboard=resolve(studio,'../web/public');

export default defineConfig(({mode,command})=>{
  const env=loadEnv(mode,studio,'VITE_');
  const endpoints={
    prod:env.VITE_PROD_API_URL || 'https://34.42.43.54.sslip.io',
    dev:env.VITE_DEV_API_URL || 'https://136.112.250.36.sslip.io',
    local:env.VITE_LOCAL_API_URL || 'http://localhost:8080',
  };
  const webUrls={
    prod:env.VITE_PROD_WEB_URL || 'https://davidmnoll.github.io/robo1/',
    dev:env.VITE_DEV_WEB_URL || 'https://storage.googleapis.com/robo1-489405-dev-frontend/index.html',
    local:env.VITE_LOCAL_WEB_URL || 'http://localhost:4173/',
  };
  const developer=mode==='studio-dev' || command==='serve';
  return {
    root:dashboard,base:'./',publicDir:false,server:{port:1420,strictPort:true},
    build:{outDir:resolve(studio,'dist'),emptyOutDir:false,target:'safari16'},
    plugins:[{
      name:'packaged-station-client',
      transformIndexHtml:{order:'pre',handler(html){
        const settings=JSON.stringify({developer,endpoints,webUrls}).replace(/</g,'\\u003c');
        return html.replace('<head>',`<head><script>window.stationDesktop=${settings}</script>`)
          .replace('%VITE_API_BASE_URL%','')
          .replace('<script src="https://cdn.jsdelivr.net/npm/nipplejs@0.10.2/dist/nipplejs.min.js"></script>',
                   ()=>'<script>'+readFileSync(resolve(dashboard,'nipplejs.js'),'utf8')+'</script>');
      }},
      async configureServer(server){
        const host=await createServer({configFile:resolve(studio,'vite.config.ts'),root:studio,base:'/host/',
          mode:'studio-dev',server:{middlewareMode:true,hmr:false}});
        server.middlewares.use((req,res,next)=>{if(req.url?.startsWith('/host/'))host.middlewares(req,res,next);else next();});
        server.httpServer?.once('close',()=>host.close());
      },
    }],
  };
});
