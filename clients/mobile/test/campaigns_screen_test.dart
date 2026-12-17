import 'dart:async';
import 'dart:collection';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/campaigns_screen.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';
import 'package:synth_mobile/relative_time.dart' show compactLocalTime;

import 'overflow_actions.dart';
import 'recent_history_fixture.dart';
import 'retrospective_fixture.dart';

const _path = '/api/v1/factory/campaigns';
const _overview = '/api/v1/factory/overview';
const _started = '2026-03-01T00:15:00+05:30';
const _finished = '2026-03-05T07:25:00-03:00';
const _asOf = '2026-03-05T04:30:55Z';

typedef _Json = Map<String, Object?>;

final class _Wire implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse>>();
  final visits = <Uri>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/api/v1/status' || uri.path == '/health') {
      return const FactoryResponse(404, []);
    }
    visits.add(uri);
    return replies.removeFirst();
  }

  @override
  void close() {}
}

FactoryResponse _ok(_Json data) => FactoryResponse(
  200,
  utf8.encode(
    jsonEncode({'schema_version': 1, 'generated_at': _asOf, ...data}),
  ),
);

FactoryResponse _forbidden() =>
    FactoryResponse(403, utf8.encode('{"detail":{"code":"admin_required"}}'));

FactoryResponse _counts() => _ok({
  'counts': {
    'total': 1,
    'active': 1,
    'attention': 0,
    'queued': 0,
    'review': 0,
    'unknown': 0,
    'finished': 0,
  },
});

FactoryResponse _page(
  List<_Json> rows, {
  int? live,
  int finished = 0,
  bool finishedPage = false,
}) => _ok({
  'campaigns': rows,
  'total': finishedPage ? finished : (live ?? rows.length),
  'counts': {'live': live ?? rows.length, 'finished': finished},
  'has_more': false,
  'next_cursor': null,
});

_Json _measure(int? value, {String? reason, int? unknown}) => {
  'value': value,
  'reason': reason,
  'unknown_count': unknown,
  'coverage': value == null
      ? 'unavailable'
      : unknown != null
      ? 'partial'
      : 'full',
  'reasons': [if (reason != null) reason],
};

_Json _row({
  int id = 1,
  String? team = 'Release crew',
  String selector = 'label:release',
  String status = 'active',
  _Json? merged,
  _Json? inScope,
  String? source = 'live',
}) => {
  'id': id,
  'team': team == null ? null : {'id': id, 'name': team},
  'selector': selector,
  'status': status,
  'started_at': _started,
  'finished_at': status == 'finished' ? _finished : null,
  'merged': merged ?? _measure(34),
  'in_scope': inScope ?? _measure(63),
  'source': source == null ? null : {'kind': source, 'as_of': _asOf},
  'repositories': [],
  'repositories_unknown_reason': null,
};

String _cardDate(WidgetTester t, String iso) =>
    compactLocalTime(t.element(find.byType(CampaignsScreen)), DateTime.parse(iso));

Future<void> _screen(
  WidgetTester t,
  _Wire wire, {
  Brightness mode = Brightness.light,
}) async {
  final client = FactoryClient(transport: wire, now: t.binding.clock.now);
  addTearDown(client.close);
  await t.pumpWidget(
    MaterialApp(
      theme: blueHourTheme(mode),
      home: CampaignsScreen(
        client: client,
        origin: Uri.https('factory.invalid'),
        onSignInRequired: () => fail('Unexpected 401'),
      ),
    ),
  );
  await t.pumpAndSettle();
}

Future<void> _overviewApp(WidgetTester t, _Wire wire) async {
  await t.pumpWidget(
    SynthMobile(
      client: FactoryClient(transport: wire, now: t.binding.clock.now),
    ),
  );
  await t.pumpAndSettle();
  await t.tap(find.byKey(const ValueKey('nav-campaigns')));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  await t.pump();
}

_Wire _finishedWire({bool shell = false}) => _Wire()..replies.addAll([
  if (shell) ...[_counts(), _page([])],
  _page([], live: 0, finished: 1),
  _page([_row(id: 9, status: 'finished', source: 'frozen')], live: 0, finished: 1, finishedPage: true),
]);

Future<void> _openRetro(WidgetTester t) async {
  final action = find.byKey(const ValueKey('open-retrospective-9'));
  await t.ensureVisible(action);
  await t.tap(action);
  await t.pumpAndSettle();
}

void main() {
  setUp(mockRecentControllerHistory);
  const healthPath = '/api/v1/factory/campaigns/9/health';
  const pacePath = '/api/v1/agent-teams/campaigns/9/pace-summary';

  testWidgets('active, finishing and unknown cards have no retrospective action or reads', (t) async {
    final wire = _Wire()..replies.add(_page([
      _row(), _row(id: 2, status: 'finishing'), _row(id: 3, status: 'future'),
    ]));
    await _screen(t, wire);
    await t.scrollUntilVisible(find.text('Unknown'), 200);
    expect(find.text('View retrospective', skipOffstage: false), findsNothing);
    expect(wire.visits.map((u) => u.path), [_path]);
  });

  testWidgets('finished records are read on demand; missing pace does not erase frozen timing', (t) async {
    final wire = _finishedWire()..replies.addAll([
      _ok(finalHealth(_asOf)), _ok(storedPace(_asOf)),
      _ok({...finalHealth(_asOf), 'item_time': {'timed': 0, 'items': 0}}), _ok(storedPace(_asOf, recorded: false)),
      _ok(finalHealth(_asOf, recorded: false)), _ok(storedPace(_asOf, recorded: false)),
    ]);
    await _screen(t, wire);
    expect(wire.visits.map((u) => u.path), [_path, _path]);
    final target = find.bySemanticsLabel('View retrospective for release');
    expect(t.getSize(target).height, greaterThanOrEqualTo(48));
    await _openRetro(t);
    expect(find.text('4 of 6 items timed'), findsOneWidget);
    final order = t.semantics.simulatedAccessibilityTraversal()
        .map((node) => node.getSemanticsData().label).join('\n');
    expect(order, matches(RegExp(
      'Final snapshot.*4 of 6 items timed.*Pace summary.*Release coordinator.*Most of the wait came before dispatch.*The median queue wait',
      dotAll: true,
    )));
    expect(t.widget<LinearProgressIndicator>(find.byType(LinearProgressIndicator)).value, 4/6);
    expect(find.text('Recorded cost: \$4.82 (partial coverage)'), findsOneWidget);
    expect(find.text('Snapshot v1 · a newer snapshot exists'), findsOneWidget);
    final quote = find.text('Median queue wait: 9.0 minutes · partial coverage · n=5');
    await t.ensureVisible(quote);
    expect(quote, findsOneWidget);
    await refreshVisible(t);
    expect(find.text('0 of 0 items timed'), findsOneWidget);
    expect(find.byType(LinearProgressIndicator), findsNothing);
    expect(find.text('Not recorded'), findsOneWidget);
    expect(quote, findsNothing);
    await refreshVisible(t);
    expect(find.text('No final snapshot or pace summary was stored for this campaign.'), findsOneWidget);
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    expect(find.text('Campaigns'), findsOneWidget);
    expect(wire.visits.skip(2).map((u) => u.path), [healthPath, pacePath, healthPath, pacePath, healthPath, pacePath]);
  });

  testWidgets('only explicit reasons confirm missing campaign records', (t) async {
    final wire = _finishedWire()..replies.addAll([
      _ok({
        ...finalHealth(_asOf, recorded: false),
        'item_time_reason': 'future_reason',
      }),
      _ok(storedPace(_asOf, recorded: false)),
    ]);
    await _screen(t, wire);
    await _openRetro(t);
    expect(find.text('Unavailable'), findsOneWidget);
    expect(find.text('Pace summary'), findsOneWidget);
    expect(find.text('Not recorded'), findsOneWidget);

    for (final (source, reason, expected) in [
      ('unavailable', null, 'Unavailable'),
      ('unavailable', 'no_snapshot', 'Not recorded'),
      ('frozen', 'future_reason', 'Item timing: unavailable'),
      ('frozen', null, 'Item timing: unavailable'),
      ('frozen', 'item_time_invalid', 'Item timing: unavailable'),
      ('frozen', 'snapshot_without_item_time', 'Item timing: not recorded'),
      ('frozen', 'no_snapshot', 'Item timing: not recorded'),
    ]) {
      wire.replies.addAll([
        _ok({
          ...finalHealth(_asOf, recorded: source == 'frozen'),
          'item_time': null,
          'item_time_reason': reason,
        }),
        _ok(storedPace(_asOf)),
      ]);
      await refreshVisible(t);
      expect(find.text(expected), findsOneWidget, reason: '$source / $reason');
      expect(find.text('Snapshot v1 · a newer snapshot exists'), findsOneWidget);
    }
  });

  testWidgets('Back while health is pending never starts the pace read', (t) async {
    final pending = Completer<FactoryResponse>();
    final wire = _finishedWire()..replies.add(pending.future);
    await _screen(t, wire);
    final open = find.byKey(const ValueKey('open-retrospective-9'));
    await t.ensureVisible(open);
    await t.tap(open);
    await t.pump();
    await t.pump(const Duration(milliseconds: 400));
    expect(wire.visits.last.path, healthPath);
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    pending.complete(_ok(finalHealth(_asOf)));
    await t.pump();
    expect(wire.visits.map((u) => u.path), [_path, _path, healthPath]);
  });

  testWidgets('429 pauses both reads and never presents an unavailable read as Not recorded', (t) async {
    final wire = _finishedWire()..replies.addAll([
      _ok(finalHealth(_asOf)), const FactoryResponse(429, [], retryAfter: '60'),
      _ok(finalHealth(_asOf)), _ok(storedPace(_asOf)),
      const FactoryResponse(503, []),
    ]);
    await _screen(t, wire);
    await _openRetro(t);
    expect(find.text('Retrospective unavailable'), findsOneWidget);
    expect(find.text('Not recorded'), findsNothing);
    await expectRefreshDisabled(t);
    await t.pump(const Duration(seconds: 30));
    expect(wire.visits.length, 4);
    await t.pump(const Duration(seconds: 30));
    await t.pumpAndSettle();
    expect(find.text('4 of 6 items timed'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Stale · refresh failed'), findsOneWidget);
    expect(find.text('4 of 6 items timed'), findsOneWidget);
    expect(wire.visits.skip(2).map((u) => u.path), [healthPath, pacePath, healthPath, pacePath, healthPath]);
  });

  for (final deniedOn in [healthPath, pacePath]) {
    testWidgets('403 at $deniedOn clears only the retrospective', (t) async {
      final wire = _finishedWire()
        ..replies.addAll([
          _ok(finalHealth(_asOf)),
          _ok(storedPace(_asOf)),
          if (deniedOn == pacePath) _ok(finalHealth(_asOf)),
          _forbidden(),
          _page([_row(team: 'Current team')]),
        ]);
      await _screen(t, wire);
      await _openRetro(t);
      expect(find.text('4 of 6 items timed'), findsOneWidget);
      expect(find.text('Pace summary'), findsOneWidget);
      await refreshVisible(t);
      expect(find.text('Not allowed'), findsOneWidget);
      expect(find.textContaining('admin_required'), findsOneWidget);
      expect(find.text('4 of 6 items timed'), findsNothing);
      expect(find.text('Pace summary'), findsNothing);
      expect(find.text('Retrospective unavailable'), findsNothing);
      expect(find.text('Retry'), findsNothing);
      await expectRefreshDisabled(t);
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.skip(2).map((u) => u.path), [
        healthPath,
        pacePath,
        healthPath,
        if (deniedOn == pacePath) pacePath,
      ]);
      await t.binding.handlePopRoute();
      await t.pumpAndSettle();
      expect(find.text('Current team'), findsOneWidget);
    });

    testWidgets('401 at $deniedOn clears every route and stops polling', (t) async {
      final wire = _finishedWire(shell: true)..replies.addAll([
        _ok(finalHealth(_asOf)), _ok(storedPace(_asOf)),
        if (deniedOn == pacePath) _ok(finalHealth(_asOf)),
        const FactoryResponse(401, []),
      ]);
      await _overviewApp(t, wire);
      await _openRetro(t);
      expect(find.text('4 of 6 items timed'), findsOneWidget);
      await refreshVisible(t);
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(find.textContaining('Release crew', skipOffstage: false), findsNothing);
      expect(find.text('4 of 6 items timed', skipOffstage: false), findsNothing);
      final count = wire.visits.length;
      expect(wire.visits.last.path, deniedOn);
      await t.tap(find.byKey(const ValueKey('nav-campaigns')));
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.length, count);
    });
  }

  for (final (raw, title, kind) in [
    ('milestone:Sample release', 'Sample release', 'Milestone'),
    ('label:platform:android', 'platform:android', 'Label'),
    ('project:Sample release', 'project:Sample release', null),
    ('milestone: ', 'milestone: ', null),
  ]) {
    testWidgets('campaign display preserves selector meaning: $raw', (t) async {
      final wire = _Wire()..replies.add(_page([_row(selector: raw)]));
      await _screen(t, wire);
      expect(find.text(title), findsOneWidget);
      expect(find.bySemanticsLabel(kind == null ? title : '$title, $kind'), findsOneWidget);
      if (kind != null) {
        expect(find.text(kind), findsOneWidget);
        expect(find.text(raw), findsNothing);
      } else {
        expect(find.text('Milestone'), findsNothing);
        expect(find.text('Label'), findsNothing);
      }
    });
  }

  for (final (reason, message) in [
    (
      'not_read_yet',
      'Progress not read yet. Open this campaign in the web UI to read it.',
    ),
    ('no_snapshot', 'No snapshot was recorded for this campaign.'),
    ('before_recording', 'This campaign predates progress recording.'),
    ('future_reason', 'future_reason'),
  ]) {
    testWidgets(
      'a missing snapshot explains $reason without hiding the campaign',
      (t) async {
        final finished = reason != 'not_read_yet';
        final wire = _Wire();
        if (finished) wire.replies.add(_page([], live: 0, finished: 1));
        wire.replies.add(
          _page(
            [
              _row(
                team: null,
                status: finished ? 'finished' : 'active',
                source: null,
                merged: _measure(null, reason: reason),
                inScope: _measure(null, reason: reason),
              ),
            ],
            live: finished ? 0 : 1,
            finished: finished ? 1 : 0,
            finishedPage: finished,
          ),
        );
        await _screen(t, wire);
        expect(find.text('Retired team'), findsOneWidget);
        expect(find.bySemanticsLabel('release, Label'), findsOneWidget);
        expect(find.text(finished ? 'Finished' : 'Active'), findsOneWidget);
        expect(find.text('Started: ${_cardDate(t, _started)}'), findsOneWidget);
        if (finished)
          expect(
            find.text('Finished: ${_cardDate(t, _finished)}'),
            findsOneWidget,
          );
        expect(
          find.text('Progress unknown'),
          reason == 'future_reason' ? findsOneWidget : findsNothing,
        );
        expect(find.text(message), findsOneWidget);
        if (reason == 'future_reason') {
          expect(
            t.widget<Text>(find.text(reason)).style!.fontSize,
            lessThan(
              t.widget<Text>(find.text('Progress unknown')).style!.fontSize!,
            ),
          );
        }
        expect(find.text('No snapshot yet'), findsOneWidget);
        expect(find.textContaining('as of'), findsNothing);
        expect(find.byType(LinearProgressIndicator), findsNothing);
        expect(wire.visits.every((uri) => uri.path == _path), isTrue);
      },
    );
  }

  testWidgets('different missing measures keep both explanations', (t) async {
    final wire = _Wire()
      ..replies.addAll([
        _page([
          _row(
            source: null,
            merged: _measure(null, reason: 'not_read_yet'),
            inScope: _measure(null, reason: 'incomplete_inventory'),
          ),
        ]),
        _page([
          _row(source: null, merged: _measure(null), inScope: _measure(null)),
        ]),
      ]);
    await _screen(t, wire);
    expect(
      find.text(
        'Progress not read yet. Open this campaign in the web UI to read it.',
      ),
      findsOneWidget,
    );
    expect(find.text('Progress unknown'), findsOneWidget);
    expect(find.text('incomplete_inventory'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Progress unknown'), findsOneWidget);
    expect(find.text('incomplete_inventory'), findsNothing);
    expect(find.byType(LinearProgressIndicator), findsNothing);
  });

  for (final mode in Brightness.values) {
    testWidgets(
      'zero, partial and full progress use the Blue-Hour roles in $mode',
      (t) async {
        final wire = _Wire();
        for (final value in [0, 34, 63]) {
          wire.replies.add(
            _page([
              _row(
                merged: _measure(
                  value,
                  unknown: value == 34 ? 2 : null,
                  reason: value == 34 ? 'unread_outcome' : null,
                ),
                inScope: _measure(63, unknown: value == 34 ? 5 : null),
              ),
            ]),
          );
        }
        await _screen(t, wire, mode: mode);
        for (final value in [0, 34, 63]) {
          if (value != 0) await refreshVisible(t);
          final indicator = find.byType(LinearProgressIndicator);
          final bar = t.widget<LinearProgressIndicator>(indicator);
          final context = t.element(indicator);
          expect(bar.value, value / 63);
          expect(bar.color, BlueHourRoles.of(context).success);
          expect(bar.backgroundColor, BlueHourRoles.of(context).accent);
          expect(find.text('$value of 63 merged'), findsOneWidget);
          expect(
            t.getSemantics(find.bySemanticsLabel('Campaign progress')).value,
            '$value of 63 merged',
          );
          expect(
            find.text('Merged: 2 unknown'),
            value == 34 ? findsOneWidget : findsNothing,
          );
          expect(
            find.text('In scope: 5 unknown'),
            value == 34 ? findsOneWidget : findsNothing,
          );
          expect(
            find.text('unread_outcome'),
            value == 34 ? findsOneWidget : findsNothing,
          );
          expect(find.text('Progress unknown'), findsNothing);
          expect(
            find.text(
              'Counts from a live snapshot · as of ${_cardDate(t, _asOf)}',
            ),
            findsOneWidget,
          );
        }
      },
    );
  }

  testWidgets(
    'one known measure stays visible; a known empty scope is not unknown',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          _page([
            _row(
              merged: _measure(null, reason: 'missing_events', unknown: 1),
              inScope: _measure(12),
            ),
          ]),
          _page([
            _row(
              merged: _measure(0),
              inScope: _measure(null, reason: 'missing_scope'),
            ),
          ]),
          _page([_row(merged: _measure(0), inScope: _measure(0))]),
        ]);
      await _screen(t, wire);
      expect(find.text('In scope: 12'), findsOneWidget);
      expect(find.text('missing_events'), findsOneWidget);
      expect(find.text('Merged: 1 unknown'), findsOneWidget);
      expect(find.byType(LinearProgressIndicator), findsNothing);
      await refreshVisible(t);
      expect(find.text('Merged: 0'), findsOneWidget);
      expect(find.text('missing_scope'), findsOneWidget);
      expect(find.byType(LinearProgressIndicator), findsNothing);
      await refreshVisible(t);
      expect(find.text('0 of 0 merged'), findsOneWidget);
      expect(find.text('Progress unknown'), findsNothing);
      expect(find.byType(LinearProgressIndicator), findsNothing);
    },
  );

  testWidgets(
    'large type wraps plain campaign text and exposes its progress to TalkBack',
    (t) async {
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(320, 800);
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.view.reset);
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      const team = 'Disposable release team with a deliberately long name';
      const selector = '[release team](https://example.invalid/long-selector)';
      final wire = _Wire()
        ..replies.add(_page([_row(team: team, selector: selector)]));
      await _screen(t, wire);
      expect(find.text(team), findsOneWidget);
      expect(
        t.widget<Text>(find.text(selector)).style?.fontFamily,
        'monospace',
      );
      await t.ensureVisible(find.text('34 of 63 merged'));
      await t.pumpAndSettle();
      expect(
        t.getSemantics(find.bySemanticsLabel('Campaign progress')).value,
        '34 of 63 merged',
      );
      await t.ensureVisible(find.textContaining('Counts from a live snapshot'));
      await t.pumpAndSettle();
      expect(t.takeException(), isNull);
      await expectLater(t, meetsGuideline(labeledTapTargetGuideline));
    },
  );

  testWidgets(
    'overview opens live cards first and load more reads finished cards only on demand',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          _counts(),
          _page([]), // Overview headline discovery.
          _page([_row(status: 'finishing')], finished: 1),
          const FactoryResponse(503, []),
          _page(
            [
              _row(
                id: 2,
                team: 'Retired backlog',
                status: 'finished',
                source: 'frozen',
              ),
            ],
            live: 1,
            finished: 1,
            finishedPage: true,
          ),
        ]);
      await _overviewApp(t, wire);
      expect(find.text('Finishing'), findsOneWidget);
      expect(find.text('Retired backlog'), findsNothing);
      await t.ensureVisible(find.text('Load more'));
      await t.tap(find.text('Load more'));
      await t.pumpAndSettle();
      await t.ensureVisible(find.text('Retry'));
      expect(find.text('Retired backlog'), findsNothing);
      await t.tap(find.text('Retry'));
      await t.pumpAndSettle();
      await t.ensureVisible(find.text('Retired backlog'));
      expect(
        find.text(
          'Counts from a frozen snapshot · as of ${_cardDate(t, _asOf)}',
        ),
        findsOneWidget,
      );
      expect(wire.visits.map((uri) => uri.path), [
        _overview,
        _path,
        _path,
        _path,
        _path,
      ]);
      expect(wire.visits.skip(2).map((uri) => uri.queryParameters['status']), [
        'live',
        'finished',
        'finished',
      ]);
      await t.binding.handlePopRoute();
      await t.pumpAndSettle();
      expect(find.text('Needs you'), findsOneWidget);
    },
  );

  for (final read in ['first page', 'refresh', 'next page']) {
    testWidgets('403 on $read clears campaigns and stops polling', (t) async {
      final wire = _Wire()
        ..replies.addAll([
          if (read != 'first page') _page([_row()], finished: 1),
          _forbidden(),
        ]);
      await _screen(t, wire);
      if (read != 'first page') {
        expect(find.text('Release crew'), findsOneWidget);
        if (read == 'next page') {
          await t.ensureVisible(find.text('Load more'));
          await t.tap(find.text('Load more'));
          await t.pumpAndSettle();
        } else {
          await refreshVisible(t);
        }
      }
      expect(find.text('Not allowed'), findsOneWidget);
      expect(find.textContaining('admin_required'), findsOneWidget);
      expect(find.text('Controller unavailable'), findsNothing);
      expect(find.text('Release crew', skipOffstage: false), findsNothing);
      expect(find.textContaining('loaded ·'), findsNothing);
      expect(find.text('Load more'), findsNothing);
      expect(find.text('Retry'), findsNothing);
      await expectRefreshDisabled(t);
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.map((uri) => uri.queryParameters['status']), [
        'live',
        if (read == 'refresh') 'live',
        if (read == 'next page') 'finished',
      ]);
    });
  }

  testWidgets(
    'pending, unavailable, empty, stale and sign-in states stay distinct',
    (t) async {
      final first = Completer<FactoryResponse>();
      final pendingRefresh = Completer<FactoryResponse>();
      final wire = _Wire()
        ..replies.addAll([
          _counts(),
          _page([]),
          first.future,
          _page([]),
          _page([_row()]),
          pendingRefresh.future,
          const FactoryResponse(401, []),
        ]);
      await _overviewApp(t, wire);
      expect(find.bySemanticsLabel('Reading campaigns'), findsOneWidget);
      expect(find.byType(LinearProgressIndicator), findsNothing);
      expect(find.text('No campaigns'), findsNothing);
      first.complete(const FactoryResponse(503, []));
      await t.pumpAndSettle();
      expect(find.text('Controller unavailable'), findsOneWidget);
      expect(find.text('No campaigns'), findsNothing);
      await t.tap(find.text('Retry'));
      await t.pumpAndSettle();
      expect(find.text('No campaigns'), findsOneWidget);
      await t.tap(find.text('Refresh'));
      await t.pumpAndSettle();
      expect(find.text('34 of 63 merged'), findsOneWidget);
      final stamp = t
          .widget<Tooltip>(
            find.byWidgetPredicate(
              (w) =>
                  w is Tooltip &&
                  (w.message ?? '').startsWith('Last successful read:'),
            ),
          )
          .message!;
      expect(find.text('Read just now'), findsOneWidget);
      await chooseOverflow(t, 'Refresh');
      expect(find.bySemanticsLabel('Reading campaigns'), findsNothing);
      expect(find.text('34 of 63 merged'), findsOneWidget);
      pendingRefresh.complete(const FactoryResponse(503, []));
      await t.pumpAndSettle();
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.byTooltip(stamp), findsOneWidget);
      expect(find.text('34 of 63 merged'), findsOneWidget);
      await t.tap(find.text('Retry'));
      await t.pumpAndSettle();
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(find.text('Release crew', skipOffstage: false), findsNothing);
      await t.tap(find.byKey(const ValueKey('nav-campaigns')));
      await t.pumpAndSettle();
      expect(find.text('Sign-in required'), findsOneWidget);
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.length, 7);
    },
  );

  testWidgets(
    'campaigns inherit overview backoff and refresh only in the foreground',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          const FactoryResponse(429, [], retryAfter: '60'),
          _page([_row()]),
          _counts(),
          _page([]),
        ]);
      await _overviewApp(t, wire);
      await t.pumpAndSettle();
      expect(
        find.descendant(
          of: find.byKey(const ValueKey('campaigns-list')),
          matching: find.textContaining('Rate limited'),
        ),
        findsOneWidget,
      );
      expect(t.widget<FilledButton>(find.widgetWithText(FilledButton, 'Retry')).onPressed, isNull);
      expect(find.bySemanticsLabel('Reading campaigns'), findsNothing);
      await expectRefreshDisabled(t);
      await t.drag(find.byType(CustomScrollView), const Offset(0, 360));
      await t.pumpAndSettle();
      expect(wire.visits.map((u) => u.path), [_overview]);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.hidden);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.map((u) => u.path), [_overview]);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.hidden);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await t.pumpAndSettle();
      expect(find.text('Release crew'), findsOneWidget);
      expect(wire.visits.map((u) => u.path), [_overview, _path]);
      await t.binding.handlePopRoute();
      await t.pumpAndSettle();
      expect(
        find.descendant(
          of: find.byKey(const ValueKey('tile-total')),
          matching: find.text('View all 1'),
        ),
        findsOneWidget,
      );
      expect(wire.visits.map((u) => u.path), [
        _overview,
        _path,
        _overview,
        _path,
      ]);
    },
  );
}
