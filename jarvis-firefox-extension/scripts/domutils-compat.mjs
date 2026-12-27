import {registerHooks} from 'node:module';

// domutils 4 stopped re-exporting isTag. Keep both of Cheerio's selector
// engines on the patched traversal code until they import isTag themselves.
export * from 'domutils';
export {isTag} from 'domhandler';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'domutils' && /\/node_modules\/(cheerio-select|css-select)\//.test(context.parentURL)) {
      return {url: import.meta.url, shortCircuit: true};
    }
    return nextResolve(specifier, context);
  },
});
