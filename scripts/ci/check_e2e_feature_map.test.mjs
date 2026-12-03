import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import test from 'node:test';
import { activeSpecPaths, collectNativeSurfaces, collectRoutes, validateFeatureMap } from './check_e2e_feature_map.mjs';

const ts = createRequire(resolve('frontend/package.json'))('typescript');
const parse = text => ts.createSourceFile('fixture.tsx', text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const inventory = {
  features: new Set(['items']),
  routes: new Set(['/items']),
  nativeSurfaces: new Set(['history']),
};
const active = 'g0/items.spec.ts';
const inactive = 'g1/items.spec.ts';
const exists = path => path === active || path === inactive;
const activeSpecs = activeSpecPaths({ version: 1, journeys: [['chromium', active, 'opens an item']] });
const validMap = {
  features: [{ key: 'items', specs: [active] }],
  routes: [{ key: '/items', specs: [active] }],
  nativeSurfaces: [{ key: 'history', specs: [active] }],
};

function validate(map) {
  return validateFeatureMap(map, inventory, activeSpecs, exists);
}

test('inventories route patterns including nested and index routes and native surfaces', () => {
  const routes = collectRoutes(ts, parse(`
    import { Route as R } from 'react-router-dom';
    import * as Router from 'react-router-dom';
    const tree = <Routes>
      <R index />
      <R path="items/">
        <R index />
        <R><R path=":itemId" /></R>
        <R path={'/items/create'} />
        <Router.Route path="details" />
      </R>
      <R path="*" />
    </Routes>;
  `));
  assert.deepEqual([...routes], ['/', '/items', '/items/:itemId', '/items/create', '/items/details', '/*']);
  assert.deepEqual([...collectNativeSurfaces(ts, parse('export type NativeSurface = "history" | "settings";'))],
    ['history', 'settings']);
  assert.throws(() => collectRoutes(ts, parse(`
    import { Route } from 'react-router-dom';
    const tree = <Route path={dynamicPath} />;
  `)), /Route path must be a string literal/);
});

test('reports missing, stale and duplicate entries', () => {
  assert.deepEqual(validate({
    features: [],
    routes: [validMap.routes[0], validMap.routes[0], { key: '/removed', specs: [active] }],
    nativeSurfaces: [],
  }), [
    'features "items": missing entry',
    'routes "/items": duplicate entry',
    'routes "/removed": unknown entry',
    'nativeSurfaces "history": missing entry',
  ]);
  assert.deepEqual(validate({ ...validMap, routes: [] }), ['routes "/items": missing entry']);
});

test('requires named specs to exist and appear in the active journey manifest', () => {
  assert.deepEqual(validate({ ...validMap, features: [{ key: 'items', specs: [
    'g2/missing.spec.ts', inactive, '../outside.spec.ts',
  ] }] }), [
    'features "items": missing spec g2/missing.spec.ts',
    'features "items": no active journeys in g1/items.spec.ts',
    'features "items": invalid spec path "../outside.spec.ts"',
  ]);
  assert.throws(() => activeSpecPaths({ version: 1, journeys: [['chromium']] }), /Invalid spec file/);
});

test('requires active specs on every entry and rejects gap fields', () => {
  assert.deepEqual(validate(validMap), []);
  assert.deepEqual(validate({ ...validMap, nativeSurfaces: [{ key: 'history', specs: [active], gap: 'Read flow remains open.' }] }), [
    'nativeSurfaces "history": unexpected entry field gap',
  ]);
  assert.deepEqual(validate({ ...validMap, nativeSurfaces: [{ key: 'history', gap: ' ', specs: [] }] }), [
    'nativeSurfaces "history": unexpected entry field gap',
    'nativeSurfaces "history": specs must be a nonempty list',
  ]);
  assert.deepEqual(validate({ ...validMap, nativeSurfaces: [{ key: 'history' }] }), [
    'nativeSurfaces "history": specs must be a nonempty list',
  ]);
});
