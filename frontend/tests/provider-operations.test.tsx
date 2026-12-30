import { useEffect, useState } from 'react'
import { render, act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom'
import { ProviderProvider, useProviderContext } from '../src/contexts/ProviderContext'
import { HarnessesPage } from '../src/features/harnesses/HarnessesPage'
import { NativeRoute } from '../src/features/native-settings/NativeRoute'
import { nativeAccess, nativeAdapter, updateNativeCatalog, updateNativeMetadata, assertNativeAction } from '../src/features/native-settings/surfaceRegistry'
import { refreshProviderOperations, resetProviderOperations, isProviderOperations, useProviderOperations } from '../src/hooks/useProviders'
import { apiClient } from '../src/lib/api'
import { providerOperationKeys, type AgentProviderId, type AgentProviderStatus, type ProviderOperations } from '../src/types/providers'
import fixture from './fixtures/provider-operations/v1/catalog.json'
import { jsonResponse, operationsFixtureResponse, renderRoute, settle } from './helpers/factory'
import { fixtureFetch, asAdmin } from './helpers/authStatus'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

vi.mock('../src/features/config/ConfigViewerPage', () => ({ ConfigViewerPage: function Editor() {
  const { selectedProviderId } = useProviderContext()
  const [setting,setSetting] = useState('')
  useEffect(() => { void apiClient(selectedProviderId === 'codex-cli' ? 'codex-config' : 'config').catch(() => undefined) }, [selectedProviderId])
  return <><p>Mounted {selectedProviderId} editor</p><input aria-label="Unsaved setting" value={setting} onChange={e=>setSetting(e.target.value)}/></>
} }))
vi.mock('../src/features/plans/PlanDetailPage', () => ({ PlanDetailPage: () => <p>Mounted plan</p> }))
vi.mock('../src/features/plans/PlansPage', () => ({ PlansPage: () => <p>Mounted plans</p> }))
vi.mock('../src/features/sessions/SessionViewPage', () => ({ SessionViewPage: () => <p>Mounted transcript</p> }))
vi.mock('../src/contexts/DashboardContext', () => ({
 DashboardProvider: ({children}: {children: React.ReactNode}) => children,
 useDashboard: () => ({stats: {providerId:'codex-cli',warnings:[],unsupportedFeatures:[], sessionMetricKind:'live',settingsKeys:0},loading:false,error:null,lastFetched:null,refreshDashboard:()=>undefined}),
}))
vi.mock('../src/contexts/ProjectContext', () => ({ useProjectContext: () => ({ projects: [], activeProject: null, knownFolders: [], pageFolders: [], setProjectPath: () => undefined, addProject: async () => undefined }) }))

const catalogs = fixture.providers as unknown as Record<AgentProviderId, ProviderOperations>
const scenarios = fixture.scenarios as unknown as Record<string, ProviderOperations>
const ids = Object.keys(catalogs) as AgentProviderId[]
const statuses = ids.map(id => ({ id, display_name: id, installed: true, version: 'fixture', config_paths: {}, binary_path: null, capabilities: {config:true,plugins:true,usage:true}, capability_matrix: {...catalogs[id].native_capabilities, config:{state:'write_capable'},plugins:{state:'write_capable'},usage:{state:'supported'}} })) as AgentProviderStatus[]
function answer(path: string) { return operationsFixtureResponse(path) ?? jsonResponse(path === 'providers' ? {providers:statuses} : {}) }
function native(path = '/harnesses/codex-cli/config', route = '/harnesses/:providerId/:surface', element = <NativeRoute />) {
 window.history.replaceState({}, '', path)
 return renderRoute(<ProviderProvider>{element}</ProviderProvider>, path, route)
}
function probe(id: AgentProviderId) { function Probe() { const c = useProviderOperations(id); return <p>{c.state}</p> } return <Probe/> }
function deferred<T>() { let resolve!: (value:T)=>void; const promise=new Promise<T>(r=>{resolve=r}); return {promise,resolve} }
function clearProviderScenario() {
 cleanup()
 resetProviderOperations()
 vi.restoreAllMocks()
 vi.useRealTimers()
 vi.unstubAllGlobals()
}
function prepareProviderScenario() {
 // Harness settings editors are an admin read (useAdminReadAccess).
 asAdmin()
 resetProviderOperations()
 updateNativeMetadata([])
 localStorage.clear()
 window.history.replaceState({}, '', '/')
}
function resetProviderScenario() {
 clearProviderScenario()
 sessionStorage.clear()
 prepareProviderScenario()
}
beforeEach(prepareProviderScenario)
afterEach(clearProviderScenario)

describe('accepted provider operations', () => {
 // invariant
 it("validates each provider and intersects its catalog with the frozen static adapters", () => {
  for (const id of ids) {
   resetProviderScenario()
   try {
    const catalog=catalogs[id]
    expect(isProviderOperations(catalog,id)).toBe(true)
    expect(Object.keys(catalog.operations).sort()).toEqual([...providerOperationKeys].sort())
    updateNativeMetadata(statuses); updateNativeCatalog(id,catalog)
    for(const [surface,reported] of Object.entries(catalog.native_surfaces)) {
     const adapter=nativeAdapter(id,surface)
     const access=nativeAccess(id,surface)
     if(!adapter) expect(access).toBeNull()
     else { expect(reported.adapter_id).toBe(`${id}:${surface}:${adapter.component}`); expect(access).toBe(reported.access==='read_only'?'read_only':'write_capable') }
    }
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify(id)}`, { cause: error })
   }
  }
 })
 // invariant
 it('shows compact harness cards without technical details', async () => {
  localStorage.setItem('albiex-synth-city:selected-provider','pi-cli')
  const {requests}=fixtureFetch(answer)
  renderRoute(<ProviderProvider><HarnessesPage/></ProviderProvider>,'/harnesses','/harnesses'); await settle()
  expect(screen.getAllByRole('article')).toHaveLength(8)
  // Antigravity CLI and real-provider oh-my-pi launch are blocked.
  expect(screen.getAllByText('Ready')).toHaveLength(6)
  expect(screen.getAllByText('No settings pages in Synth City')).toHaveLength(6)
  expect(screen.queryByText(/Credentials|Operations and conditions|No team slot selected/)).toBeNull()
  expect(screen.queryByRole('button',{name:'Refresh observations'})).toBeNull()
  expect(requests.filter(r=>r.path.endsWith('/operations'))).toHaveLength(8)
  expect(requests.every(r=>r.method==='GET')).toBe(true)
  expect(localStorage.getItem('albiex-synth-city:selected-provider')).toBe('pi-cli')
 })
 // invariant
 it("shows sourced operations, credentials and generic session unknowns on ready harness pages", async () => {
  for (const id of ids.filter(id => catalogs[id].readiness.configuration.state === 'ready')) {
   resetProviderScenario()
   try {
    window.history.replaceState({},'',`/harnesses/${id}`)
    fixtureFetch(answer)
    renderRoute(<ProviderProvider><HarnessesPage/></ProviderProvider>,`/harnesses/${id}`,'/harnesses/:providerId'); await settle()
    expect(screen.getByText('Technical details').closest('details')).not.toHaveAttribute('open')
    expect(screen.getByText('Configured for launch')).toBeInTheDocument()
    expect(screen.getByText(/Credentials not checked/)).toBeInTheDocument()
    expect(screen.getByText(/No team slot selected/)).toBeInTheDocument()
    expect(screen.getByText('Operations and conditions')).toBeInTheDocument()
    expect(screen.getByRole('button',{name:'Refresh observations'})).toBeInTheDocument()
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify(id)}`, { cause: error })
   }
  }
 })
 // invariant
 it('shows Antigravity CLI as not configured for launch, with its unproven Mail reason, under Technical details', async () => {
  window.history.replaceState({},'','/harnesses/antigravity-cli')
  fixtureFetch(answer)
  renderRoute(<ProviderProvider><HarnessesPage/></ProviderProvider>,'/harnesses/antigravity-cli','/harnesses/:providerId'); await settle()
  expect(screen.getByText('Technical details').closest('details')).not.toHaveAttribute('open')
  expect(screen.queryByText('Configured for launch')).toBeNull()
  expect(screen.getByText(/Mail tool calls and registration are not proven yet/)).toBeInTheDocument()
  expect(screen.getByText(/Credentials not checked/)).toBeInTheDocument()
  expect(screen.getByText('Operations and conditions')).toBeInTheDocument()
 })
 // invariant
 it("preserves blocked and unknown configuration states without claiming readiness", async () => {
  for (const name of ['binary_missing','mail_not_positively_configured','pending','probe_failed']) {
   resetProviderScenario()
   try {
    fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(scenarios[name]):answer(path))
    renderRoute(<ProviderProvider><HarnessesPage/></ProviderProvider>,'/harnesses/codex-cli','/harnesses/:providerId');await settle()
    expect(screen.queryByText('Configured for launch')).toBeNull()
    expect(screen.getByText(name==='binary_missing'||name==='mail_not_positively_configured'?'Configuration blocked':'Configuration unknown')).toBeInTheDocument()
    expect(screen.getByText(/Credentials not checked/)).toBeInTheDocument()
    expect(screen.getByText(/No team slot selected/)).toBeInTheDocument()
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify(name)}`, { cause: error })
   }
  }
 })
 // invariant
 it('does not fetch the catalog in independent delivery consumers', async () => {
  const {requests}=fixtureFetch(answer)
  renderRoute(<ProviderProvider><p>Delivery fixture</p></ProviderProvider>);await settle()
  expect(requests.map(r=>r.path)).toEqual(['providers'])
 })
})

describe('required catalog native guards', () => {
 // invariant
 it('waits for the catalog before mounting or fetching the editor, with canonical context independent of saved preference', async () => {
  localStorage.setItem('albiex-synth-city:selected-provider','pi-cli')
  const pending=deferred<Response>();const {requests}=fixtureFetch(path=>path.endsWith('/operations')?pending.promise:answer(path))
  native();await settle()
  expect(screen.queryByText(/Mounted/)).toBeNull();expect(requests.map(r=>r.path)).toEqual(['providers','providers/codex-cli/operations'])
  await act(async()=>{pending.resolve(jsonResponse(catalogs['codex-cli']))});await settle()
  expect(screen.getByText('Mounted codex-cli editor')).toBeInTheDocument()
  expect(requests.map(r=>r.path)).toContain('codex-config');expect(requests.map(r=>r.path)).not.toContain('config')
  expect(localStorage.getItem('albiex-synth-city:selected-provider')).toBe('pi-cli')
 })
 // invariant
 it("fails closed before any native API fetch when the catalog cannot authorize the route", async () => {
  for (const failure of ['http_error','missing','wrong_provider','wrong_schema','missing_operation','bound_generic_session']) {
   resetProviderScenario()
   try {
    const broken=structuredClone(catalogs['codex-cli'])
    const value:unknown=failure==='missing'?{}:failure==='wrong_provider'?catalogs['claude-code']:failure==='wrong_schema'?{...broken,schema_version:2}:broken
    if(failure==='missing_operation') delete (broken.operations as Partial<typeof broken.operations>).launch
    if(failure==='bound_generic_session') broken.readiness.session={...broken.readiness.session,state:'bound',team_id:1,slot_id:2,member_id:3,session_id:4,observed_provider:'codex-cli'}
    const {requests}=fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(value,failure==='http_error'?503:200):answer(path))
    native();await settle()
    expect(screen.getByText('Native page unavailable')).toBeInTheDocument();expect(screen.queryByText(/Mounted/)).toBeNull()
    await expect(apiClient('codex-config')).rejects.toThrow(/unavailable/)
    expect(requests.map(r=>r.path)).toEqual(['providers','providers/codex-cli/operations'])
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify(failure)}`, { cause: error })
   }
  }
 })
 // invariant
 it("blocks adapter mismatch on canonical and legacy routes", async () => {
  for (const path of ['/harnesses/codex-cli/config','/config']) {
   resetProviderScenario()
   try {
    localStorage.setItem('albiex-synth-city:selected-provider','codex-cli')
    const {requests}=fixtureFetch(p=>p.endsWith('/operations')?jsonResponse(scenarios.adapter_mismatch):answer(p))
    native(path,path==='/config'?'/config':'/harnesses/:providerId/:surface',path==='/config'?<NativeRoute surface="config"/>:<NativeRoute/>);await settle()
    expect(screen.getByText('Native page unavailable')).toBeInTheDocument();expect(requests.every(r=>r.path==='providers'||r.path.endsWith('/operations'))).toBe(true)
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify(path)}`, { cause: error })
   }
  }
 })
 // invariant
 it("refuses explicit write overrides when configuration access is narrowed", async () => {
  for (const name of ['read_only_config','unknown_config']) {
   resetProviderScenario()
   try {
    fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(scenarios[name]):answer(path));native();await settle()
    expect(screen.getByText(name==='read_only_config'?'Native settings are read-only':'Native page unavailable')).toBeInTheDocument()
    expect(screen.queryByText(/Mounted/)).toBeNull()
    expect(()=>assertNativeAction('codex-cli','config','codex-config','PATCH','write_capable')).toThrow()
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify(name)}`, { cause: error })
   }
  }
 })
 // invariant
 it('keeps nested MCP/plugin restrictions even when the config catalog grants writes', async () => {
  const c=structuredClone(catalogs['codex-cli']);c.native_surfaces.mcp.access='read_only';c.native_surfaces.plugins.access='read_only'
  const {requests}=fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(c):answer(path));native();await settle()
  const before=requests.length
  await expect(apiClient('providers/codex-cli/mcp',{method:'POST'})).rejects.toThrow(/does not permit/)
  await expect(apiClient('providers/codex-cli/plugins/example',{method:'DELETE'})).rejects.toThrow(/does not permit/)
  expect(requests).toHaveLength(before)
 })
 // invariant
 it("guards plan and session detail routes before mount", async () => {
  for (const [path, route, detail] of [['/harnesses/codex-cli/plans/example','/harnesses/:providerId/plans/:filename','plan'],['/sessions/project/id','/sessions/:projectFolder/:sessionId','session']]) {
   resetProviderScenario()
   try {
    localStorage.setItem('albiex-synth-city:selected-provider','claude-code')
    const {requests}=fixtureFetch(p=>p.endsWith('/operations')?jsonResponse({},503):answer(p))
    native(path,route,<NativeRoute surface={detail==='plan'?'plans':'sessions'} detail={detail as 'plan'|'session'}/>);await settle()
    expect(screen.getByText('Native page unavailable')).toBeInTheDocument();expect(screen.queryByText(/Mounted/)).toBeNull()
    expect(requests.every(r=>r.path==='providers'||r.path.endsWith('/operations'))).toBe(true)
   } catch (error) {
    throw new Error(`Scenario ${JSON.stringify([path, route, detail])}`, { cause: error })
   }
  }
 })
 // invariant
 it('guards unavailable summary data sources despite a valid summary adapter', async()=>{
  const c=structuredClone(catalogs['codex-cli']); c.native_surfaces.config={...c.native_surfaces.config,state:'unavailable',adapter_id:null,access:'none'}
  const {requests}=fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(c):answer(path))
  window.history.replaceState({},'','/harnesses/codex-cli')
  renderRoute(<ProviderProvider><HarnessesPage/></ProviderProvider>,'/harnesses/codex-cli','/harnesses/:providerId');await settle()
  expect(screen.getByRole('heading',{name:'Codex CLI'})).toBeInTheDocument()
  const before=requests.length;await expect(apiClient('codex-config')).rejects.toThrow(/unavailable/);await expect(apiClient('providers/codex-cli/features')).rejects.toThrow(/unavailable/);expect(requests).toHaveLength(before)
 })
 // invariant
 it('gives a native page a breadcrumb, a sub-navigation of its harness and a tab title', async () => {
  fixtureFetch(answer); native('/harnesses/codex-cli/config'); await settle()
  const crumbs=screen.getByRole('navigation',{name:'Breadcrumb'})
  expect(within(crumbs).getByRole('link',{name:'Harnesses'})).toHaveAttribute('href','/harnesses')
  expect(within(crumbs).getByRole('link',{name:'Codex CLI'})).toHaveAttribute('href','/harnesses/codex-cli')
  expect(within(crumbs).getByText('Configuration')).toHaveAttribute('aria-current','page')
  const subnav=screen.getByRole('navigation',{name:'Codex CLI pages'})
  expect(within(subnav).getByRole('link',{name:'Configuration'})).toHaveAttribute('aria-current','page')
  for(const [name,surface] of [['MCP servers','mcp'],['Plugins','plugins'],['Plans','plans']]) expect(within(subnav).getByRole('link',{name})).toHaveAttribute('href',`/harnesses/codex-cli/${surface}`)
  expect(within(subnav).getByRole('link',{name:'Codex CLI'})).toHaveAttribute('href','/harnesses/codex-cli')
  expect(document.title).toBe('Configuration · Codex CLI · Albiex Synth City')
 })
 // invariant
 it('shows View only on a read-only native page and restores the tab title on leaving',async()=>{
  const before=document.title
  fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(scenarios.read_only_config):answer(path))
  const view=native('/harnesses/codex-cli/plans'); await settle()
  expect(screen.getByText('View only')).toBeInTheDocument()
  expect(document.title).toBe('Plans · Codex CLI · Albiex Synth City')
  view.unmount()
  expect(document.title).toBe(before)
 })
 // invariant
 it('sets no tab title for a name that an object inherits', async()=>{
  for (const [provider,surface] of [['claude-code','constructor'],['codex-cli','constructor'],['codex-cli','toString'],['claude-code','__proto__']]) {
   const before=document.title
   fixtureFetch(answer); const view=native(`/harnesses/${provider}/${surface}`); await settle()
   expect(screen.getByText('Native page unavailable')).toBeInTheDocument()
   expect(document.title,`${provider}/${surface}`).toBe(before)
   expect(document.title).not.toMatch(/Object|toString|native code/)
   view.unmount()
  }
 })
 // invariant
 it('permits only the known exact operations GET bootstrap and no catalog POST/subpaths', async()=>{
  const {requests}=fixtureFetch(answer);window.history.replaceState({},'', '/harnesses/codex-cli/config')
  await apiClient('providers/codex-cli/operations')
  for(const path of ['providers/foreign/operations','providers/codex-cli/operations/extra']) await expect(apiClient(path)).rejects.toThrow(/known provider GET/)
  await expect(apiClient('providers/codex-cli/operations',{method:'POST'})).rejects.toThrow(/known provider GET/)
  expect(requests).toHaveLength(1)
 })
})

describe('shared catalog observation identity',()=>{
 // invariant
 it('shares one in-flight read for two consumers',async()=>{
  const pending=deferred<Response>();const {requests}=fixtureFetch(()=>pending.promise)
  renderRoute(<>{probe('codex-cli')}{probe('codex-cli')}</>);await settle()
  expect(requests).toHaveLength(1)
  await act(async()=>pending.resolve(jsonResponse(catalogs['codex-cli'])));await settle()
  expect(screen.getAllByText('ready')).toHaveLength(2)
 })
 // invariant
 it('shares one background revalidation across consumers over a cache lifetime',async()=>{
  vi.useFakeTimers();const {requests}=fixtureFetch(()=>jsonResponse(catalogs['codex-cli']))
  renderRoute(<>{probe('codex-cli')}{probe('codex-cli')}</>);await act(async()=>{await vi.advanceTimersByTimeAsync(0)})
  expect(requests).toHaveLength(1)
  await act(async()=>{await vi.advanceTimersByTimeAsync(60_000)})
  expect(requests).toHaveLength(2);expect(screen.getAllByText('ready')).toHaveLength(2)
 })
 // invariant
 it('settles a stalled read at its deadline, retries and rejects the retired response despite ignored abort',async()=>{
  vi.useFakeTimers();const old=deferred<Response>();let calls=0;let signal:AbortSignal|undefined
  fixtureFetch((_path,_query,options)=>{if(++calls===1){signal=options?.signal as AbortSignal;return old.promise}return jsonResponse(scenarios.read_only_config)})
  updateNativeMetadata(statuses);renderRoute(<>{probe('codex-cli')}{probe('codex-cli')}</>);await settle()
  const first=refreshProviderOperations('codex-cli');let settled=false;void first.then(()=>{settled=true})
  await act(async()=>{await vi.advanceTimersByTimeAsync(9_999)})
  expect(settled).toBe(false);expect(signal?.aborted).toBe(false);expect(screen.getAllByText('loading')).toHaveLength(2);expect(calls).toBe(1)
  await act(async()=>{await vi.advanceTimersByTimeAsync(1);await first})
  expect(settled).toBe(true);expect(signal?.aborted).toBe(true);expect(screen.getAllByText('error')).toHaveLength(2);expect(nativeAccess('codex-cli','config')).toBeNull()
  await act(async()=>refreshProviderOperations('codex-cli'));expect(calls).toBe(2);expect(nativeAccess('codex-cli','config')).toBe('read_only')
  await act(async()=>old.resolve(jsonResponse(catalogs['codex-cli'])));await settle()
  expect(nativeAccess('codex-cli','config')).toBe('read_only');expect(screen.getAllByText('ready')).toHaveLength(2)
 })
 // invariant
 it('automatically retries retired stalled reads without overlapping a logical flight',async()=>{
  vi.useFakeTimers();let calls=0;const signals:AbortSignal[]=[]
  fixtureFetch((_path,_query,options)=>{calls++;signals.push(options?.signal as AbortSignal);return calls<3?new Promise<Response>(()=>undefined):jsonResponse(catalogs['codex-cli'])})
  renderRoute(<>{probe('codex-cli')}{probe('codex-cli')}</>);await settle()
  await act(async()=>{await vi.advanceTimersByTimeAsync(10_000)});expect(screen.getAllByText('error')).toHaveLength(2);expect(signals[0].aborted).toBe(true)
  await act(async()=>{await vi.advanceTimersByTimeAsync(60_000)});expect(calls).toBe(2);expect(screen.getAllByText('loading')).toHaveLength(2)
  await act(async()=>{await vi.advanceTimersByTimeAsync(10_000)});expect(signals[1].aborted).toBe(true);expect(screen.getAllByText('error')).toHaveLength(2)
  await act(async()=>{await vi.advanceTimersByTimeAsync(60_000)});expect(calls).toBe(3);expect(screen.getAllByText('ready')).toHaveLength(2)
 })
 // invariant
 it('rejects an overdue response when suspension prevented the deadline timer from running',async()=>{
  vi.useFakeTimers();const pending=deferred<Response>();let calls=0;let signal:AbortSignal|undefined
  fixtureFetch((_path,_query,options)=>{if(++calls===1){signal=options?.signal as AbortSignal;return pending.promise}return jsonResponse(catalogs['codex-cli'])})
  updateNativeMetadata(statuses);renderRoute(probe('codex-cli'));await settle();const flight=refreshProviderOperations('codex-cli')
  vi.setSystemTime(Date.now()+10_001)
  await act(async()=>{pending.resolve(jsonResponse(catalogs['codex-cli']));await flight});await settle()
  expect(signal?.aborted).toBe(true);expect(screen.getByText('error')).toBeInTheDocument();expect(nativeAccess('codex-cli','config')).toBeNull()
  await act(async()=>refreshProviderOperations('codex-cli'));expect(calls).toBe(2);expect(screen.getByText('ready')).toBeInTheDocument()
 })
 // invariant
 it('a refresh retires an overdue flight before starting recovery even if its timer was suspended',async()=>{
  vi.useFakeTimers();const old=deferred<Response>();let calls=0;let signal:AbortSignal|undefined
  fixtureFetch((_path,_query,options)=>{if(++calls===1){signal=options?.signal as AbortSignal;return old.promise}return jsonResponse(scenarios.adapter_mismatch)})
  updateNativeMetadata(statuses);const first=refreshProviderOperations('codex-cli');vi.setSystemTime(Date.now()+10_001)
  await refreshProviderOperations('codex-cli');await first;expect(signal?.aborted).toBe(true);expect(calls).toBe(2)
  old.resolve(jsonResponse(catalogs['codex-cli']));await settle();expect(nativeAccess('codex-cli','config')).toBeNull()
 })
 // invariant
 it('revokes retained dirty editor input at a stalled refresh deadline and never remounts from its late response',async()=>{
  vi.useFakeTimers();const pending=deferred<Response>();let calls=0;let signal:AbortSignal|undefined
  const {requests}=fixtureFetch((path,_query,options)=>{if(path.endsWith('/operations')&&++calls===2){signal=options?.signal as AbortSignal;return pending.promise}return answer(path)})
  native();await settle();fireEvent.change(screen.getByRole('textbox',{name:'Unsaved setting'}),{target:{value:'Unsaved deadline edit'}})
  let flight!:Promise<void>;act(()=>{flight=refreshProviderOperations('codex-cli')})
  await act(async()=>{await vi.advanceTimersByTimeAsync(9_999)});expect(screen.getByRole('textbox',{name:'Unsaved setting'})).toHaveValue('Unsaved deadline edit')
  await act(async()=>{await vi.advanceTimersByTimeAsync(1);await flight});expect(signal?.aborted).toBe(true);expect(screen.queryByRole('textbox',{name:'Unsaved setting'})).toBeNull()
  const before=requests.length;await expect(apiClient('codex-config',{method:'PATCH'})).rejects.toThrow(/unavailable/);expect(requests).toHaveLength(before)
  await act(async()=>pending.resolve(jsonResponse(catalogs['codex-cli'])));await settle();expect(screen.queryByText(/Mounted/)).toBeNull()
  await act(async()=>refreshProviderOperations('codex-cli'));await settle();expect(screen.getByRole('textbox',{name:'Unsaved setting'})).toHaveValue('')
 })
 // invariant
 it('does not let an invalidated late response reinstall permissions',async()=>{
  const old=deferred<Response>();let calls=0;fixtureFetch(()=>++calls===1?old.promise:jsonResponse(scenarios.adapter_mismatch))
  updateNativeMetadata(statuses)
  const first=refreshProviderOperations('codex-cli');resetProviderOperations()
  await refreshProviderOperations('codex-cli');old.resolve(jsonResponse(catalogs['codex-cli']));await first
  expect(nativeAccess('codex-cli','config')).toBeNull()
 })
 // invariant
 it('revokes permissions and retains no permissive data after failed revalidation',async()=>{
  let fail=false;const {requests}=fixtureFetch(path=>path.endsWith('/operations')&&fail?jsonResponse({},503):answer(path))
  native();await settle();expect(screen.getByText('Mounted codex-cli editor')).toBeInTheDocument()
  fail=true;await act(async()=>refreshProviderOperations('codex-cli'));await settle()
  expect(screen.queryByText(/Mounted/)).toBeNull()
  const before=requests.length;await expect(apiClient('codex-config',{method:'PATCH'})).rejects.toThrow(/unavailable/);expect(requests).toHaveLength(before)
 })
 // invariant
 it('preserves unsaved editor state during healthy catalog revalidation',async()=>{
  const pending=deferred<Response>();let reads=0;const {requests}=fixtureFetch(path=>path.endsWith('/operations')&&++reads===2?pending.promise:answer(path))
  native();await settle();fireEvent.change(screen.getByRole('textbox',{name:'Unsaved setting'}),{target:{value:'Keep this edit'}})
  let flight!:Promise<void>;act(()=>{flight=refreshProviderOperations('codex-cli')})
  expect(screen.getByRole('textbox',{name:'Unsaved setting'})).toHaveValue('Keep this edit')
  await act(async()=>{pending.resolve(jsonResponse(catalogs['codex-cli']));await flight});await settle()
  expect(screen.getByRole('textbox',{name:'Unsaved setting'})).toHaveValue('Keep this edit')
  expect(requests.filter(r=>r.path==='codex-config')).toHaveLength(1)
 })
 // invariant
 it('revokes an expired retained catalog on visible-tab resume while its refresh is stalled',async()=>{
  const pending=deferred<Response>();let reads=0;const {requests}=fixtureFetch(path=>path.endsWith('/operations')&&++reads===2?pending.promise:answer(path))
  native();await settle();let flight!:Promise<void>;act(()=>{flight=refreshProviderOperations('codex-cli')})
  const time=Date.now();vi.spyOn(Date,'now').mockReturnValue(time+60_001)
  Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'})
  act(()=>document.dispatchEvent(new Event('visibilitychange')));await settle()
  expect(screen.queryByText(/Mounted/)).toBeNull()
  const before=requests.length;await expect(apiClient('codex-config',{method:'PATCH'})).rejects.toThrow(/unavailable/);expect(requests).toHaveLength(before)
  await act(async()=>{pending.resolve(jsonResponse({},503));await flight});await settle()
  expect(screen.getByText('Native page unavailable')).toBeInTheDocument()
 })
 // invariant
 it('expires cached permissions before a newly mounted route can fetch',async()=>{
  fixtureFetch(answer);updateNativeMetadata(statuses);await refreshProviderOperations('codex-cli')
  const time=Date.now();vi.spyOn(Date,'now').mockReturnValue(time+60_001)
  expect(nativeAccess('codex-cli','config')).toBeNull()
  const {requests}=fixtureFetch(path=>path.endsWith('/operations')?jsonResponse({},503):answer(path));native();await settle()
  expect(screen.queryByText(/Mounted/)).toBeNull();expect(requests.map(r=>r.path)).not.toContain('codex-config')
 })
 // invariant
 it('retains the current provider identity after an older route response arrives',async()=>{
  const old=deferred<Response>();const {requests}=fixtureFetch(path=>path==='providers/codex-cli/operations'?old.promise:answer(path))
  function Switch(){const navigate=useNavigate();return <><button onClick={()=>{window.history.replaceState({},'', '/harnesses/claude-code/config');navigate('/harnesses/claude-code/config')}}>Switch route</button><NativeRoute/></>}
  window.history.replaceState({},'', '/harnesses/codex-cli/config')
  render(<MemoryRouter initialEntries={['/harnesses/codex-cli/config']}><ProviderProvider><Routes><Route path="/harnesses/:providerId/:surface" element={<Switch/>}/></Routes></ProviderProvider></MemoryRouter>)
  await settle();fireEvent.click(screen.getByText('Switch route'));await settle();expect(screen.getByText('Mounted claude-code editor')).toBeInTheDocument()
  await act(async()=>old.resolve(jsonResponse(catalogs['codex-cli'])));await settle()
  expect(screen.getByText('Mounted claude-code editor')).toBeInTheDocument();expect(requests.map(r=>r.path)).not.toContain('codex-config')
 })
 // invariant
 it('narrows dashboard native destinations with the same catalog intersection',async()=>{
  fixtureFetch(path=>path.endsWith('/operations')?jsonResponse(scenarios.read_only_config):answer(path))
  renderRoute(<ProviderProvider><HarnessesPage/></ProviderProvider>,'/harnesses/codex-cli','/harnesses/:providerId');await settle()
  const tile=(name:string)=>screen.getByRole('link',{name}).closest('li') as HTMLElement
  expect(within(tile('Configuration')).getByText('View only')).toBeInTheDocument()
  expect(within(tile('Plans')).getByText('View only')).toBeInTheDocument()
  expect(screen.getByRole('link',{name:'Configuration'})).toHaveAttribute('href','/harnesses/codex-cli/config')
 })
})
