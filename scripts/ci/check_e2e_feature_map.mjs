import { readFileSync, readdirSync, statSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const sections = ['features', 'routes', 'nativeSurfaces'];

function routeImports(ts, source) {
  const named = new Set();
  const namespaces = new Set();
  for (const node of source.statements) {
    if (!ts.isImportDeclaration(node) || node.moduleSpecifier.text !== 'react-router-dom') continue;
    const bindings = node.importClause?.namedBindings;
    if (!bindings) continue;
    if (ts.isNamespaceImport(bindings)) {
      namespaces.add(bindings.name.text);
      continue;
    }
    for (const element of bindings.elements) {
      if ((element.propertyName ?? element.name).text === 'Route') named.add(element.name.text);
    }
  }
  return { named, namespaces };
}

export function collectRoutes(ts, source) {
  const { named, namespaces } = routeImports(ts, source);
  const routes = new Set();

  function isRouteTag(tagName) {
    if (ts.isIdentifier(tagName)) return named.has(tagName.text);
    return ts.isPropertyAccessExpression(tagName) && ts.isIdentifier(tagName.expression) &&
      namespaces.has(tagName.expression.text) && tagName.name.text === 'Route';
  }

  function visit(node, parentPath) {
    const tag = ts.isJsxElement(node) ? node.openingElement : node;
    if ((ts.isJsxOpeningElement(tag) || ts.isJsxSelfClosingElement(tag)) &&
        isRouteTag(tag.tagName)) {
      const attributes = tag.attributes.properties;
      if (attributes.some(ts.isJsxSpreadAttribute)) throw new Error('Route attributes must be explicit');
      const attribute = name => attributes.find(item => ts.isJsxAttribute(item) && item.name.getText(source) === name);
      const path = attribute('path');
      const index = attribute('index');
      let currentPath = parentPath;
      if (path) {
        const initializer = path.initializer;
        const value = initializer && ts.isJsxExpression(initializer) ? initializer.expression : initializer;
        if (!value || !ts.isStringLiteralLike(value)) {
          throw new Error(`Route path must be a string literal: ${path.getText(source)}`);
        }
        const absolute = value.text.startsWith('/') ? value.text : `${parentPath}/${value.text}`;
        currentPath = absolute.replace(/\/{2,}/g, '/').replace(/\/$/, '') || '/';
        routes.add(currentPath);
      }
      if (index) {
        const initializer = index.initializer;
        if (path || (initializer && (!ts.isJsxExpression(initializer) ||
            initializer.expression?.kind !== ts.SyntaxKind.TrueKeyword))) {
          throw new Error(`Index route must use a static index flag and have no path: ${index.getText(source)}`);
        }
        routes.add(currentPath);
      }
      if (ts.isJsxElement(node)) node.children.forEach(child => visit(child, currentPath));
      return;
    }
    ts.forEachChild(node, child => visit(child, parentPath));
  }

  visit(source, '/');
  if (!routes.size) throw new Error('No static routes found in App.tsx');
  return routes;
}

export function collectNativeSurfaces(ts, source) {
  const declaration = source.statements.find(node => ts.isTypeAliasDeclaration(node) && node.name.text === 'NativeSurface');
  if (!declaration) throw new Error('NativeSurface type is missing from surfaceRegistry.tsx');
  const members = ts.isUnionTypeNode(declaration.type) ? declaration.type.types : [declaration.type];
  const surfaces = new Set();
  for (const member of members) {
    if (!ts.isLiteralTypeNode(member) || !ts.isStringLiteral(member.literal)) {
      throw new Error('NativeSurface must list its names as string literals');
    }
    surfaces.add(member.literal.text);
  }
  return surfaces;
}

function parseSource(ts, filename) {
  const source = ts.createSourceFile(filename, readFileSync(filename, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  if (source.parseDiagnostics.length) throw new Error(`Cannot parse ${filename}`);
  return source;
}

function readInventory(frontend) {
  const ts = createRequire(join(frontend, 'package.json'))('typescript');
  const features = readdirSync(join(frontend, 'src/features'), { withFileTypes: true });
  return {
    features: new Set(features.filter(entry => entry.isDirectory()).map(entry => entry.name)),
    routes: collectRoutes(ts, parseSource(ts, join(frontend, 'src/App.tsx'))),
    nativeSurfaces: collectNativeSurfaces(ts, parseSource(ts, join(frontend, 'src/features/native-settings/surfaceRegistry.tsx'))),
  };
}

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isSpecPath(path) {
  return typeof path === 'string' && path.endsWith('.spec.ts') && !path.includes('\\') && !path.includes('\0') &&
    path.split('/').every(part => part !== '' && part !== '.' && part !== '..');
}

export function activeSpecPaths(manifest) {
  if (manifest?.version !== 1 || !Array.isArray(manifest.journeys) || !manifest.journeys.length) {
    throw new Error('Expected a version 1 manifest with active journeys');
  }
  // The existing shard verifier writes [project, spec file, ...titles] for each active journey.
  return new Set(manifest.journeys.map(journey => {
    if (!Array.isArray(journey) || !isSpecPath(journey[1])) throw new Error('Invalid spec file in the active journey manifest');
    return journey[1];
  }));
}

export function validateFeatureMap(map, inventory, activeSpecs, specExists) {
  if (!isObject(map)) return ['Expected a feature map object'];
  const problems = Object.keys(map).filter(section => !sections.includes(section)).map(section => `Unknown section ${section}`);
  for (const section of sections) {
    if (!Array.isArray(map[section])) {
      problems.push(`${section}: expected an array of entries`);
      continue;
    }
    const seen = new Set();
    for (const entry of map[section]) {
      if (!isObject(entry) || typeof entry.key !== 'string' || !entry.key.trim()) {
        problems.push(`${section}: every entry needs a key`);
        continue;
      }
      const label = `${section} ${JSON.stringify(entry.key)}`;
      if (seen.has(entry.key)) problems.push(`${label}: duplicate entry`);
      if (!inventory[section].has(entry.key)) problems.push(`${label}: unknown entry`);
      seen.add(entry.key);
      if (Object.keys(entry).some(key => !['key', 'specs', 'gap'].includes(key))) problems.push(`${label}: unexpected entry field`);
      const hasGap = typeof entry.gap === 'string' && !!entry.gap.trim();
      if (Object.hasOwn(entry, 'gap') && !hasGap) problems.push(`${label}: gap needs a description`);
      if (!hasGap && !Object.hasOwn(entry, 'specs')) problems.push(`${label}: add specs or describe a gap`);
      if (!Object.hasOwn(entry, 'specs')) continue;
      if (!Array.isArray(entry.specs) || !entry.specs.length) {
        problems.push(`${label}: specs must be a nonempty list`);
        continue;
      }
      if (new Set(entry.specs).size !== entry.specs.length) problems.push(`${label}: duplicate spec path`);
      for (const path of entry.specs) {
        if (!isSpecPath(path)) problems.push(`${label}: invalid spec path ${JSON.stringify(path)}`);
        else if (!specExists(path)) problems.push(`${label}: missing spec ${path}`);
        else if (!activeSpecs.has(path)) problems.push(`${label}: no active journeys in ${path}`);
      }
    }
    for (const key of inventory[section]) {
      if (!seen.has(key)) problems.push(`${section} ${JSON.stringify(key)}: missing entry`);
    }
  }
  return problems;
}

function main(args) {
  if (args.length !== 2) throw new Error('Usage: node check_e2e_feature_map.mjs FRONTEND ACTIVE_MANIFEST');
  const [frontend, manifestFile] = args.map(arg => resolve(arg));
  const testDir = join(frontend, 'e2e');
  const map = JSON.parse(readFileSync(join(testDir, 'feature-map.json'), 'utf8'));
  const specs = activeSpecPaths(JSON.parse(readFileSync(manifestFile, 'utf8')));
  const inventory = readInventory(frontend);
  const problems = validateFeatureMap(map, inventory, specs, path =>
    statSync(join(testDir, path), { throwIfNoEntry: false })?.isFile() ?? false);
  if (problems.length) throw new Error(problems.join('\n'));
  const gaps = sections.reduce((total, section) => total + map[section].filter(entry => entry.gap).length, 0);
  console.log(`Feature map covers ${inventory.features.size} feature directories, ${inventory.routes.size} routes, ` +
    `and ${inventory.nativeSurfaces.size} native surfaces (${gaps} entries record coverage gaps).`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    main(process.argv.slice(2));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
