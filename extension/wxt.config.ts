import { defineConfig } from 'wxt';

export default defineConfig({
  modules: ['@wxt-dev/module-react'],
  manifest: {
    name: 'X Media Grab',
    description: 'Download images from posts you like on X.com.',
    permissions: ['downloads', 'storage', 'alarms', 'notifications'],
  },
});