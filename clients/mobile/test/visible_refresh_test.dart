import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/visible_refresh.dart';

Widget _screen(
  WidgetTester tester,
  String name,
  Future<void> Function() read, {
  bool enabled = true,
  Object? scope,
  Duration Function()? retryIn,
  Future<void> Function()? manual,
}) => VisibleRefresh(
  enabled: enabled,
  scope: scope,
  retryIn: retryIn,
  now: tester.binding.clock.now,
  onRefresh: read,
  child: Builder(
    builder: (context) => Scaffold(
      body: TextButton(
        onPressed: () => VisibleRefresh.manual(context, onRefresh: manual),
        child: Text(name),
      ),
    ),
  ),
);

void _push(NavigatorState navigator, Widget page) {
  unawaited(
    navigator.push<void>(MaterialPageRoute<void>(builder: (_) => page)),
  );
}

void main() {
  testWidgets(
    'a rebuild keeps the deadline but uses the latest read callback',
    (tester) async {
      final revision = ValueNotifier(0);
      addTearDown(revision.dispose);
      final reads = <int>[];
      await tester.pumpWidget(
        MaterialApp(
          home: ValueListenableBuilder<int>(
            valueListenable: revision,
            builder: (_, value, _) => _screen(tester, 'Refresh', () async {
              reads.add(value);
            }),
          ),
        ),
      );
      await tester.pump(const Duration(seconds: 29));
      revision.value++;
      await tester.pump();
      expect(reads, [0]);
      await tester.pump(const Duration(seconds: 1));
      expect(reads, [0, 1]);
    },
  );

  testWidgets(
    'a manual pull during a short cooldown does not postpone recovery',
    (tester) async {
      final now = tester.binding.clock.now;
      final deadline = now().add(const Duration(seconds: 6));
      final successful = <DateTime>[];
      await tester.pumpWidget(
        MaterialApp(
          home: _screen(tester, 'Refresh', () async {
            if (!now().isBefore(deadline)) successful.add(now());
          }, retryIn: () => deadline.difference(now())),
        ),
      );
      await tester.pump(const Duration(seconds: 4));
      await tester.tap(find.text('Refresh'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));
      expect(successful, isEmpty);
      await tester.pump(const Duration(seconds: 1));
      expect(successful, [deadline]);
    },
  );

  testWidgets(
    'a slow read never accumulates ticks; manual pagination resets the interval',
    (tester) async {
      final slow = Completer<void>();
      final calls = <String>[];
      await tester.pumpWidget(
        MaterialApp(
          home: _screen(
            tester,
            'Load more',
            () async {
              calls.add('first page');
              if (!slow.isCompleted) await slow.future;
            },
            manual: () async {
              calls.add('next page');
            },
          ),
        ),
      );
      expect(calls, ['first page']);
      await tester.tap(find.text('Load more'));
      await tester.pump(const Duration(minutes: 2));
      expect(calls, ['first page']);
      slow.complete();
      await tester.pump();
      await tester.pump(const Duration(seconds: 29));
      expect(calls, ['first page']);

      await tester.tap(find.text('Load more'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 29));
      expect(calls, ['first page', 'next page']);
      await tester.pump(const Duration(seconds: 1));
      expect(calls, ['first page', 'next page', 'first page']);
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump(const Duration(minutes: 1));
      expect(calls, ['first page', 'next page', 'first page']);
    },
  );

  testWidgets(
    'only a resumed app reads; fresh returns keep their remaining time',
    (tester) async {
      final lifecycle = tester.binding.handleAppLifecycleStateChanged;
      lifecycle(AppLifecycleState.inactive);
      var calls = 0;
      await tester.pumpWidget(
        MaterialApp(
          home: _screen(tester, 'Refresh', () async {
            calls++;
          }),
        ),
      );
      expect(calls, 0);
      lifecycle(AppLifecycleState.resumed);
      await tester.pump();
      expect(calls, 1);
      lifecycle(AppLifecycleState.inactive);
      await tester.pump(const Duration(seconds: 8));
      lifecycle(AppLifecycleState.resumed);
      await tester.pump();
      await tester.pump(const Duration(seconds: 21));
      expect(calls, 1);
      await tester.pump(const Duration(seconds: 1));
      expect(calls, 2);

      lifecycle(AppLifecycleState.inactive);
      lifecycle(AppLifecycleState.hidden);
      lifecycle(AppLifecycleState.paused);
      await tester.pump(const Duration(minutes: 2));
      expect(calls, 2);
      lifecycle(AppLifecycleState.hidden);
      lifecycle(AppLifecycleState.inactive);
      await tester.pump();
      expect(calls, 2);
      lifecycle(AppLifecycleState.resumed);
      await tester.pump();
      expect(calls, 3);
    },
  );

  testWidgets(
    'covered routes and dialogs do not poll; only a stale pop catches up',
    (tester) async {
      var calls = 0;
      final navigator = GlobalKey<NavigatorState>();
      await tester.pumpWidget(
        MaterialApp(
          navigatorKey: navigator,
          home: _screen(tester, 'Home', () async {
            calls++;
          }),
        ),
      );
      final nav = navigator.currentState!;
      _push(nav, const Scaffold());
      await tester.pumpAndSettle();
      await tester.pump(const Duration(seconds: 2));
      nav.pop();
      await tester.pumpAndSettle();
      expect(calls, 1);

      unawaited(
        showDialog<void>(
          context: tester.element(find.text('Home')),
          builder: (_) => const AlertDialog(content: Text('Dialog')),
        ),
      );
      await tester.pumpAndSettle();
      await tester.pump(const Duration(minutes: 2));
      expect(calls, 1);
      nav.pop();
      await tester.pumpAndSettle();
      expect(calls, 2);
    },
  );

  testWidgets(
    'a 401-disabled tree ignores timers, manual actions and reappearance',
    (tester) async {
      var calls = 0;
      final permitted = ValueNotifier(true);
      addTearDown(permitted.dispose);
      await tester.pumpWidget(
        MaterialApp(
          home: ValueListenableBuilder<bool>(
            valueListenable: permitted,
            builder: (_, enabled, _) => _screen(tester, 'Refresh', () async {
              calls++;
              permitted.value = false;
            }, enabled: enabled),
          ),
        ),
      );
      await tester.pump();
      final nav = Navigator.of(tester.element(find.text('Refresh')));
      _push(nav, const Scaffold());
      await tester.pumpAndSettle();
      await tester.pump(const Duration(minutes: 1));
      nav.pop();
      await tester.pumpAndSettle();
      await tester.tap(find.text('Refresh'));
      await tester.pump(const Duration(minutes: 1));
      expect(calls, 1);
    },
  );

  testWidgets(
    'new screens can show cooldown immediately; ticks honor an extended deadline',
    (tester) async {
      final now = tester.binding.clock.now;
      var deadline = now().add(const Duration(minutes: 1));
      var calls = 0;
      await tester.pumpWidget(
        MaterialApp(
          home: _screen(
            tester,
            'Refresh',
            () async {
              calls++;
            },
            retryIn: () {
              final delay = deadline.difference(now());
              return delay.isNegative ? Duration.zero : delay;
            },
          ),
        ),
      );
      expect(calls, 1);
      await tester.pump(const Duration(seconds: 30));
      expect(calls, 1);
      deadline = deadline.add(const Duration(seconds: 10));
      await tester.pump(const Duration(seconds: 30));
      expect(calls, 1);
      await tester.pump(const Duration(seconds: 9));
      expect(calls, 1);
      await tester.pump(const Duration(seconds: 1));
      expect(calls, 2);
    },
  );

  testWidgets(
    'a pending manual read serializes A → B → C only within its factory',
    (tester) async {
      final slow = Completer<void>();
      final calls = <String>[];
      final navigator = GlobalKey<NavigatorState>();
      Widget page(String name, String origin) =>
          _screen(tester, name, () async {
            calls.add(name);
          }, scope: origin);
      await tester.pumpWidget(
        MaterialApp(
          navigatorKey: navigator,
          home: _screen(
            tester,
            'A',
            () async {
              calls.add('A');
            },
            scope: 'one',
            manual: () async {
              calls.add('manual A');
              await slow.future;
            },
          ),
        ),
      );
      await tester.tap(find.text('A'));
      await tester.pump();
      final nav = navigator.currentState!;
      _push(nav, page('B', 'one'));
      await tester.pumpAndSettle();
      _push(nav, page('C', 'one'));
      await tester.pumpAndSettle();
      expect(calls, ['A', 'manual A']);
      _push(nav, page('D', 'two'));
      await tester.pumpAndSettle();
      expect(calls, ['A', 'manual A', 'D']);
      nav.pop();
      await tester.pumpAndSettle();
      slow.complete();
      await tester.pumpAndSettle();
      expect(calls, ['A', 'manual A', 'D', 'C']);
    },
  );

  testWidgets(
    'returning stale rechecks the origin deadline after a popped read completes',
    (tester) async {
      final now = tester.binding.clock.now;
      var deadline = now();
      var homeReads = 0;
      final pending = Completer<void>();
      final navigator = GlobalKey<NavigatorState>();
      await tester.pumpWidget(
        MaterialApp(
          navigatorKey: navigator,
          home: _screen(
            tester,
            'Home',
            () async {
              homeReads++;
            },
            scope: 'one',
            retryIn: () => deadline.difference(now()),
          ),
        ),
      );
      final nav = navigator.currentState!;
      _push(
        nav,
        _screen(tester, 'Detail', () async {
          await pending.future;
          deadline = now().add(const Duration(minutes: 1));
        }, scope: 'one'),
      );
      await tester.pumpAndSettle();
      await tester.pump(const Duration(minutes: 1));
      nav.pop();
      await tester.pumpAndSettle();
      expect(homeReads, 1);
      pending.complete();
      await tester.pump();
      await tester.pump(const Duration(seconds: 59));
      expect(homeReads, 1);
      await tester.pump(const Duration(seconds: 1));
      expect(homeReads, 2);
    },
  );
}
