import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';
import 'package:synth_mobile/overview_controller.dart';
import 'package:synth_mobile/overview_dashboard.dart';
import 'package:synth_mobile/visible_refresh.dart';

import 'factory_fixture.dart';
import 'overflow_actions.dart';
import 'overview_campaign_fixture.dart';

final _now = DateTime.utc(2026, 12, 28, 15, 40);
final _origin = Uri.https('controller.invalid');
const _instance = '6033ba6a-cc31-4153-bfff-7dd22a7802ee';

class _Factory implements FactoryTransport {
  _Factory([FactoryResponse? host]) : host = host ?? hostReply(hostReport(_now), _now);
  FactoryResponse host;
  String role = 'admin';
  final paths = <String>[];
  int get hostReads => paths.where((path) => path == '/api/v1/health/host').length;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    paths.add(uri.path);
    if (uri.path == campaignListPath) return liveCampaignPage(const []);
    return switch (uri.path) {
      '/api/v1/auth/status' => ok({'instance_id': _instance, 'signin_enabled': true, 'device_flow_enabled': true}),
      '/api/v1/auth/me' => ok({'instance_id': _instance, 'role': role}),
      '/api/v1/health/host' => host,
      '/api/v1/agent-teams/presets' => ok({
        'presets': [
          {'id': 7, 'name': 'Release crew'},
          {'id': 8, 'name': 'Quiet team'},
        ],
      }),
      '/api/v1/factory/overview' => ok({
        'schema_version': 1,
        'generated_at': _now.toIso8601String(),
        'counts': {
          for (final key in ['total', 'attention', 'review', 'active', 'queued', 'finished', 'unknown']) key: 0,
        },
        ...quietAttention(_now),
      }),
      _ => const FactoryResponse(404, []),
    };
  }

  @override
  void close() {}
}

Future<HostStatus> _status(FactoryResponse host) =>
    FactoryClient(transport: _Factory(host)).hostStatus(_origin);

Map<String, Object?> _gap(int id, String kind) => {
  'id': id,
  'kind': kind,
  'started_at': hostTime(_now.subtract(const Duration(hours: 2))),
  'ended_at': hostTime(_now.subtract(const Duration(hours: 1))),
};

Map<String, Object?> _team(int gap, int preset, bool? needed) => {
  'gap_id': gap,
  'preset_id': preset,
  if (needed != null) 'needs_start': needed,
};

void main() {
  test('each host problem has its line, with the last time away and the teams to start', () async {
    final status = await _status(hostReply(hostReport(_now, {
      'current_readings': [
        hostDisk('8:1', 'data', '/factory/data', main: true),
        hostDisk('8:2', 'workspace', '/work'),
        hostDisk('8:3', 'system', '/tmp', read: false),
      ],
      'current_levels': [
        {'source_key': '8:1', 'reason': 'free_space', 'level': 'critical'},
        {'source_key': '8:2', 'reason': 'growth', 'level': 'warning'},
      ],
      'current_holds': {
        'restoring': true,
        'held': [['8:1', 'free_space'], ['memory', 'memory'], ['8:9', 'free_space']],
      },
      'gaps': [_gap(3, 'sleep'), _gap(2, 'computer'), _gap(1, 'computer')],
      // A held disk without a current reading is named by its stored sample.
      'readings': [
        hostPoint(_now, 'memory', 'memory', {'free_bytes': 1}),
        hostPoint(_now, '8:9', 'disk', {'folders': [['workspace', '/srv/backup']]}),
      ],
      // Only the newest restart counts, and only the teams that the controller still needs.
      'gap_teams': [_team(2, 7, true), _team(2, 8, false), _team(2, 9, true), _team(1, 8, true)],
    }), _now));
    expect(status.problems, [
      'The factory reads the host after a start. New work waits.',
      'Temporary files cannot be read',
      'Main disk is almost full (holds new work)',
      '/work fills unusually fast',
      'Memory is low (holds new work)', // the hold starts before the level
      '/srv/backup is almost full (holds new work)',
    ]);
    expect(status.away?.why, 'The computer slept.');
    expect(status.notStarted, ['Release crew', 'Team #9']);
    final older = await _status(hostReply(hostReport(_now, {
      'gaps': [_gap(2, 'computer')],
      'gap_teams': [_team(2, 7, null)], // no needs_start: nothing is said about teams
    }), _now));
    expect(older.notStarted, isEmpty);
  });

  test('a report that is old, partial or unknown is never healthy', () async {
    const unknown = 'The state of the host is not known';
    const memory = 'Memory cannot be read';
    const partial = 'The report left some disks, folders, levels or teams out.';
    expect((await _status(hostReply(hostReport(_now), _now))).problems, isEmpty);
    final old = _now.subtract(hostStaleAfter);
    // A history point that the controller does not mark as the latest, with a later time.
    final history = {'source_key': 'memory', 'kind': 'memory', 'observed_at': hostTime(_now), 'values': {'free_bytes': 1}};
    for (final (report, date, line) in <(Map<String, Object?>, DateTime?, String)>[
      (hostReport(_now, {'current_readings': null}), _now, unknown),
      (hostReport(_now), null, unknown),
      (hostReport(_now)..remove('step_seconds'), _now, unknown),
      (hostReport(old), _now, memory),
      (hostReport(_now, {'readings': [history]}), _now, memory), // nothing is marked
      (hostReport(_now, {'readings': [history, hostPoint(old, 'memory', 'memory', null)]}), _now, memory),
      for (final key in ['series', 'current_readings', 'current_folders', 'current_levels', 'gap_teams'])
        (hostReport(_now, {'left_out': {key: 1}}), _now, partial),
    ]) {
      expect((await _status(hostReply(report, date))).problems, [line]);
    }
  });

  test('a failed or damaged report is an error, and a 4.7 controller is named as such', () async {
    for (final reply in [
      const FactoryResponse(500, []),
      const FactoryResponse(200, [123]),
      hostReply(hostReport(_now)..remove('current_holds'), _now),
      hostReply(hostReport(_now, {'current_levels': 'none'}), _now),
    ]) {
      await expectLater(_status(reply), throwsA(isA<FactoryReadException>()));
    }
    expect((await _status(const FactoryResponse(404, []))).supported, isFalse);
  });

  late FactoryClient client;
  Future<OverviewController> open(WidgetTester t, _Factory wire, {DateTime Function()? clock}) async {
    t.view.devicePixelRatio = 1;
    t.view.physicalSize = const Size(390, 844);
    t.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(t.view.reset);
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    client = FactoryClient(transport: wire, now: clock ?? () => _now);
    final controller = OverviewController(client, _origin, clock: clock ?? () => _now);
    addTearDown(controller.dispose);
    await client.authMe(PhoneSession(_origin, 'token')); // the app does this when it takes a session
    await controller.refresh();
    await t.pumpWidget(MaterialApp(
      theme: blueHourTheme(Brightness.dark),
      home: Scaffold(
        body: OverviewDashboard(
          controller: controller,
          openWork: (_, {campaignId}) {},
          openCampaign: (_) {},
          openItem: (_) {},
          changeController: () {},
        ),
      ),
    ));
    await t.pumpAndSettle();
    return controller;
  }

  Future<void> shows(WidgetTester t, String line) async {
    await t.scrollUntilVisible(find.text(line), 200);
    expect(t.takeException(), isNull);
  }

  testWidgets('an admin sees the host, and a member sees none and asks for none', (t) async {
    await open(t, _Factory());
    await shows(t, 'Host healthy');
    final member = _Factory()..role = 'member';
    final controller = await open(t, member);
    expect(controller.hostShown, isFalse);
    expect(member.hostReads, 0);
    expect(find.text('Host'), findsNothing);
  });

  testWidgets('a controller of 4.7 is named instead of a healthy host', (t) async {
    await open(t, _Factory(const FactoryResponse(404, [])));
    await shows(t, 'This controller does not report the host. Update it to v4.8.');
    expect(find.text('Host healthy'), findsNothing);
  });

  testWidgets('a failed or old read takes the healthy line away, and reads are once a minute', (t) async {
    var now = _now;
    final wire = _Factory();
    final controller = await open(t, wire, clock: () => now);
    Future<void> refresh(Duration later) async {
      now = now.add(later);
      await controller.refresh();
      await t.pumpAndSettle();
    }

    await refresh(const Duration(seconds: 30));
    expect(wire.hostReads, 1);
    wire.host = const FactoryResponse(500, []);
    await refresh(const Duration(seconds: 30));
    expect(wire.hostReads, 2);
    await shows(t, 'The host state could not be read.');
    expect(find.text('Host healthy'), findsNothing);

    // Without a new read, a sample gets old: one 100 s old on arrival, and one from before a clock was set back.
    for (final (age, minutes) in [(const Duration(seconds: 100), 1), (const Duration(hours: -3), 3)]) {
      wire.host = hostReply(hostReport(_now.subtract(age)), _now);
      controller.readHostAgain();
      await refresh(Duration.zero);
      await shows(t, 'Host healthy');
      now = now.add(Duration(minutes: minutes));
      await t.pump(Duration(minutes: minutes));
      await shows(t, 'The state of the host is not known');
      expect(find.text('Host healthy'), findsNothing);
    }
  });

  testWidgets('a refused report is cleared and asked for again only by a new admin session', (t) async {
    var now = _now;
    final wire = _Factory();
    final controller = await open(t, wire, clock: () => now);
    Future<void> later() async {
      now = now.add(const Duration(minutes: 2));
      await controller.refresh();
      await t.pumpAndSettle();
    }

    wire.host = const FactoryResponse(403, []);
    await later();
    expect(controller.hostShown, isFalse);
    expect(find.text('Host healthy'), findsNothing);
    await later();
    expect(wire.hostReads, 2);
    wire.host = hostReply(hostReport(_now), _now);
    await client.authMe(PhoneSession(_origin, 'token'));
    await later();
    expect(wire.hostReads, 3);
    expect(controller.host, isNotNull);
    controller.selectOrigin(Uri.https('other.invalid'));
    expect(controller.host, isNull);
  });

  testWidgets('an unbounded report is read again only when the user asks', (t) async {
    var now = _now;
    final wire = _Factory(hostReply(hostReport(_now)..remove('step_seconds'), _now));
    final controller = await open(t, wire, clock: () => now);
    now = now.add(const Duration(minutes: 2));
    await controller.refresh();
    expect(wire.hostReads, 1);
    controller.readHostAgain();
    await controller.refresh();
    expect(wire.hostReads, 2);
  });

  testWidgets('every manual refresh of Overview reads the host again within the minute', (t) async {
    final messenger = t.binding.defaultBinaryMessenger;
    for (final (name, answer) in [
      ('recent_controllers', '[{"origin":"$_origin"}]'),
      ('sessions', 'token'),
    ]) {
      final channel = MethodChannel('synth_mobile/$name');
      messenger.setMockMethodCallHandler(channel, (call) async => call.method == 'read' ? answer : null);
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    }
    t.view.devicePixelRatio = 1;
    t.view.physicalSize = const Size(390, 844);
    addTearDown(t.view.reset);
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    final wire = _Factory();
    final start = t.binding.clock.now();
    DateTime clock() => _now.add(t.binding.clock.now().difference(start));
    await t.pumpWidget(SynthMobile(client: FactoryClient(transport: wire, now: clock)));
    await t.pumpAndSettle();
    expect(wire.hostReads, 1);

    await t.pump(const Duration(seconds: 31)); // the automatic refresh
    await t.pumpAndSettle();
    expect(wire.paths.where((path) => path == '/api/v1/factory/overview'), hasLength(2));
    expect(wire.hostReads, 1);

    await t.tap(find.byKey(const ValueKey('overview-refresh')));
    await t.pumpAndSettle();
    expect(wire.hostReads, 2);
    await t.drag(find.byType(RefreshIndicator), const Offset(0, 360));
    await t.pumpAndSettle();
    expect(wire.hostReads, 3);
    t.platformDispatcher.textScaleFactorTestValue = 2;
    await t.pumpAndSettle();
    expect(find.text('Refresh'), findsNothing); // it moved into the menu
    await chooseOverflow(t, 'Refresh');
    await t.pumpAndSettle();
    expect(wire.hostReads, 4);
  });

  testWidgets('an automatic or rate limited refresh is not an ask of the user', (t) async {
    var asked = 0;
    var wait = Duration.zero;
    await t.pumpWidget(VisibleRefresh(
      enabled: true,
      retryIn: () => wait,
      onAsked: () => asked++,
      onRefresh: () async {},
      child: const SizedBox(),
    ));
    await t.pumpAndSettle(); // the first, automatic read
    Future<void> manual() async {
      final read = VisibleRefresh.manual(t.element(find.byType(SizedBox)));
      await t.pump();
      await read;
    }

    expect(asked, 0);
    wait = const Duration(minutes: 1);
    await manual();
    expect(asked, 0);
    wait = Duration.zero;
    await manual();
    expect(asked, 1);
    await t.pumpWidget(const SizedBox()); // stops the timer
  });
}
