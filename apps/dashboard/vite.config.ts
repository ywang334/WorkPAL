import {defineConfig} from 'vite';
import {readFileSync} from 'node:fs';
const {server} = JSON.parse(readFileSync(new URL('../../workpal.json', import.meta.url), 'utf8'));
export default defineConfig({
  server:{proxy:{'/api':{target:'http://127.0.0.1:'+server.port, headers:{Origin:server.public_origin}}}},
  build:{
    outDir:process.env.DEMO_DASHBOARD_BUILD_OUT || 'dist',
    target:'chrome86',
    cssTarget:'chrome86',
    rollupOptions:{output:{manualChunks(id){
      if(id.includes('/node_modules/zrender/'))return 'chart-renderer';
      if(id.includes('/node_modules/echarts/'))return 'charts';
      if(id.includes('/node_modules/react'))return 'react';
    }}}
  }
});
