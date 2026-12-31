import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/device_sign_in.dart';
import 'package:synth_mobile/factory_client.dart';

import 'device_sign_in_fixture.dart';
import 'factory_fixture.dart';

const _github = MethodChannel('synth_mobile/github');
const _page = 'https://github.com/login/device';
const _synthetic = 'synthetic-only-session';
FactoryResponse _approved() => ok({'session_token': _synthetic});
FactoryResponse _reply(int status, String body) =>
    FactoryResponse(status, body.codeUnits);

Future<FactoryClient> _show(
  WidgetTester t,
  DeviceTransport transport, {
  Future<void> Function(PhoneSession)? onSession,
  VoidCallback? changeController,
}) async {
  final client = FactoryClient(transport: transport, now: t.binding.clock.now);
  addTearDown(client.close);
  await t.pumpWidget(
    MaterialApp(
      theme: blueHourTheme(Brightness.light),
      home: DeviceSignIn(
        client: client,
        origin: deviceOrigin,
        onSession: onSession ?? (_) async => fail('Unexpected approval'),
        changeController:
            changeController ?? () => fail('Unexpected controller change'),
      ),
    ),
  );
  return client;
}

Future<void> _advance(WidgetTester t, int seconds) async {
  await t.pump(Duration(seconds: seconds));
  await t.pump();
}

const _open = 'Copy code and open GitHub';

/// Records the platform calls, and every clipboard write that skips them.
List<MethodCall> _platform(WidgetTester t, {bool Function()? copy}) {
  final calls = <MethodCall>[];
  final messenger = t.binding.defaultBinaryMessenger;
  messenger.setMockMethodCallHandler(_github, (call) async {
    calls.add(call);
    return call.method != 'copyCode' || (copy?.call() ?? true);
  });
  messenger.setMockMethodCallHandler(SystemChannels.platform, (call) async {
    if (call.method == 'Clipboard.setData') calls.add(call);
    return null;
  });
  addTearDown(() {
    messenger.setMockMethodCallHandler(_github, null);
    messenger.setMockMethodCallHandler(SystemChannels.platform, null);
  });
  return calls;
}

List<(String, Object?)> _sent(List<MethodCall> calls) => [
  for (final call in calls) (call.method, call.arguments),
];

Future<void> _tap(WidgetTester t, String label) async {
  final target = find.text(label);
  await t.ensureVisible(target);
  await t.tap(target);
  await _advance(t, 0);
}

const _allows =
    'This app can type to your Supervisor, start it and stop it. '
    'Starting it can change which Supervisor a team has. '
    'Everything else stays read-only.';

void main() {
  testWidgets('start body carries the choice', (t) async {
    final transport = DeviceTransport();
    await _show(t, transport);
    expect(find.text(_allows), findsOneWidget);
    expect(find.text('Allow control'), findsOneWidget);
    expect(find.text('Read only'), findsOneWidget);
    expect(transport.starts, 0); // The screen says it before any code.
    await _tap(t, 'Allow control');
    expect(transport.asked, true);
    expect(transport.startKeys, {'client', 'supervisor_control'});
    expect(transport.valid, isTrue);
    await _tap(t, 'Cancel');
  });

  testWidgets('read only sends no control', (t) async {
    final transport = DeviceTransport();
    await _show(t, transport);
    await _tap(t, 'Read only');
    expect(transport.startKeys, {'client'});
    expect(transport.valid, isTrue);
    await _tap(t, 'Cancel');
  });

  testWidgets(
    'only a tap starts mobile sign-in, and only the fixed GitHub page opens',
    (t) async {
      final calls = _platform(t);
      final transport = DeviceTransport(poll: _approved);
      PhoneSession? issued;
      final confirmed = Completer<void>();
      var changes = 0;
      await _show(
        t,
        transport,
        onSession: (session) {
          issued = session;
          return confirmed.future;
        },
        changeController: () => changes++,
      );
      await _advance(t, 60);
      expect(find.text('Sign in needed'), findsOneWidget);
      expect(find.text(deviceOrigin.origin), findsOneWidget);
      expect(transport.starts, 0);
      expect(transport.polls, 0);
      await _tap(t, 'Read only');
      expect(transport.starts, 1);
      expect(find.text(deviceOrigin.origin), findsOneWidget);
      expect(find.text(fakeCode), findsOneWidget);
      expect(find.text(_page), findsOneWidget);
      expect(find.textContaining('other.invalid'), findsNothing);
      expect(calls, isEmpty);
      await _tap(t, _open);
      expect(_sent(calls), [('copyCode', fakeCode), ('openExternal', _page)]);
      expect(find.text('Code copied.'), findsOneWidget);
      await _advance(t, 4);
      expect(transport.polls, 0);
      await _advance(t, 1);
      expect(transport.polls, 1);
      expect(transport.valid, isTrue);
      expect(issued?.origin, deviceOrigin);
      expect(issued?.tokenFor(deviceOrigin) == _synthetic, isTrue);
      expect(find.text(fakeCode), findsNothing);
      expect(find.text('Cancel'), findsNothing);
      expect(find.text('Checking factory'), findsOneWidget);
      await _tap(t, 'Factories');
      expect(changes, 0);
      await _advance(t, 60);
      expect(transport.polls, 1);
      confirmed.complete();
      await t.pumpWidget(const SizedBox.shrink());
    },
  );

  testWidgets('browser refusal leaves a usable code and manual address', (
    t,
  ) async {
    t.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      _github,
      (_) async => false,
    );
    final transport = DeviceTransport(
      start: () => deviceStart({'user_code': '1a2b3c4d'}),
    );
    await _show(t, transport);
    await _tap(t, 'Read only');
    await _tap(t, _open);
    expect(find.textContaining('Could not open GitHub'), findsOneWidget);
    expect(find.text(_page), findsOneWidget);
    expect(find.text('1a2b3c4d'), findsOneWidget);
    await _tap(t, 'Cancel');
    await _advance(t, 30);
    expect(transport.polls, 0);
  });

  testWidgets('the button, a long press and a keyboard copy only the code', (
    t,
  ) async {
    final calls = _platform(t);
    await _show(t, DeviceTransport());
    await _tap(t, 'Read only');
    expect(find.text('Code copied.'), findsNothing);
    await _tap(t, 'Copy code');
    expect(_sent(calls), [('copyCode', fakeCode)]);
    expect(find.text('Code copied.'), findsOneWidget);

    await t.longPress(find.text(fakeCode));
    await t.pumpAndSettle();
    final menu = t.widget<AdaptiveTextSelectionToolbar>(
      find.byType(AdaptiveTextSelectionToolbar),
    );
    expect(menu.buttonItems!.map((item) => item.type), [
      ContextMenuButtonType.copy,
    ]);
    await t.tap(find.text('Copy'));
    await t.pumpAndSettle();
    // A long press selects one part of the code; the copy is the whole code.
    expect(_sent(calls).last, ('copyCode', fakeCode));
    expect(calls, hasLength(2));

    await t.longPress(find.text(fakeCode));
    await t.pumpAndSettle();
    await t.sendKeyDownEvent(LogicalKeyboardKey.controlLeft);
    await t.sendKeyEvent(LogicalKeyboardKey.keyC);
    await t.sendKeyUpEvent(LogicalKeyboardKey.controlLeft);
    await t.pumpAndSettle();
    expect(_sent(calls).toSet(), {('copyCode', fakeCode)});
    expect(calls, hasLength(3));
    await _tap(t, 'Cancel');
  });

  testWidgets('a refused copy says so and still opens GitHub', (t) async {
    final calls = _platform(t, copy: () => false);
    await _show(t, DeviceTransport());
    await _tap(t, 'Read only');
    await _tap(t, _open);
    expect(find.textContaining('Could not copy the code'), findsOneWidget);
    expect(find.text('Code copied.'), findsNothing);
    expect(_sent(calls).last, ('openExternal', _page));
    await _tap(t, 'Cancel');
  });

  testWidgets(
    'pending keeps the interval; slow_down raises all later poll delays',
    (t) async {
      final replies = [
        _reply(202, '{"status":"pending"}'),
        _reply(202, '{"status":"slow_down","interval_seconds":19}'),
        _reply(202, '{"status":"authorization_pending"}'),
        _reply(202, '{"status":"slow_down","interval_seconds":4}'),
        const FactoryResponse(202, []),
        _reply(202, '{'),
        _reply(429, '{"detail":"slow_down"}'),
        _reply(202, '{"status":"pending"}'),
        _approved(),
      ].iterator;
      final transport = DeviceTransport(
        start: () => deviceStart({'interval': 7}),
        poll: () {
          expect(replies.moveNext(), isTrue);
          return replies.current;
        },
      );
      var approvals = 0;
      final client = await _show(
        t,
        transport,
        onSession: (_) async {
          approvals++;
        },
      );
      await _tap(t, 'Read only');
      var count = 0;
      for (final delay in [7, 7, 19, 19, 24, 24, 24, 29, 29]) {
        await _advance(t, delay - 1);
        expect(transport.polls, count);
        await _advance(t, 1);
        expect(transport.polls, ++count);
        expect(client.retryIn(deviceOrigin), Duration.zero);
      }
      expect(approvals, 1);
      expect(transport.valid, isTrue);
    },
  );

  testWidgets(
    'poll observes Retry-After locally without pausing factory reads',
    (t) async {
      final transport = DeviceTransport(
        poll: () => const FactoryResponse(429, [], retryAfter: '41'),
      );
      final client = await _show(t, transport);
      await _tap(t, 'Read only');
      await _advance(t, 5);
      expect(client.retryIn(deviceOrigin), Duration.zero);
      await _advance(t, 40);
      expect(transport.polls, 1);
      await _advance(t, 1);
      expect(transport.polls, 2);
      await _tap(t, 'Cancel');
    },
  );

  testWidgets(
    'start rate limit cannot start a second request or retry automatically',
    (t) async {
      final transport = DeviceTransport(
        start: () => const FactoryResponse(429, [], retryAfter: '20'),
      );
      await _show(t, transport);
      await _tap(t, 'Read only');
      expect(find.textContaining('Too many sign-in attempts'), findsOneWidget);
      await _tap(t, 'Read only');
      await _advance(t, 30);
      expect(transport.starts, 1);
      transport.start = null;
      await _tap(t, 'Read only');
      expect(transport.starts, 2);
      expect(find.text(fakeCode), findsOneWidget);
      await _tap(t, 'Cancel');
    },
  );

  for (final (label, failure) in [
    ('502', () => _reply(502, '{"detail":"github_unavailable"}')),
    ('503', () => _reply(503, '{"detail":"signin_misconfigured"}')),
    ('network error', () => throw const SocketException('offline')),
  ]) {
    testWidgets('$label keeps the same code and interval until approval', (
      t,
    ) async {
      final transport = DeviceTransport(poll: failure);
      var approvals = 0;
      await _show(
        t,
        transport,
        onSession: (session) async {
          expect(session.origin, deviceOrigin);
          approvals++;
        },
      );
      await _tap(t, 'Read only');
      await _advance(t, 5);
      expect(find.text(fakeCode), findsOneWidget);
      transport.poll = _approved;
      await _advance(t, 4);
      expect(transport.polls, 1);
      await _advance(t, 1);
      expect(transport.polls, 2);
      expect(transport.starts, 1);
      expect(transport.valid, isTrue);
      expect(approvals, 1);
    });
  }

  testWidgets(
    'transient failures preserve slow-down and cannot extend expiry',
    (t) async {
      final transport = DeviceTransport(
        start: () => deviceStart({'expires_in': 24}),
        poll: () => _reply(202, '{"status":"slow_down","interval_seconds":9}'),
      );
      await _show(t, transport);
      await _tap(t, 'Read only');
      await _advance(t, 5);
      transport.poll = () => throw const SocketException('offline');
      await _advance(t, 9);
      expect(transport.polls, 2);
      expect(find.text(fakeCode), findsOneWidget);
      transport.poll = () => const FactoryResponse(502, []);
      await _advance(t, 8);
      expect(transport.polls, 2);
      await _advance(t, 1);
      expect(transport.polls, 3);
      await _advance(t, 1);
      expect(find.textContaining('The code expired'), findsOneWidget);
      expect(find.text(fakeCode), findsNothing);
      await _advance(t, 60);
      expect(transport.polls, 3);
    },
  );

  for (final (status, detail, message) in [
    (410, 'expired_token', 'The code expired'),
    (400, 'github_state_invalid', 'The code expired'),
    (403, 'access_denied', 'Sign-in was denied on GitHub'),
    (403, 'not_admitted', 'Not allowed'),
  ]) {
    testWidgets('$detail discards the code and requires a fresh tap', (
      t,
    ) async {
      final transport = DeviceTransport(
        poll: () => _reply(status, '{"detail":"$detail"}'),
      );
      await _show(t, transport);
      await _tap(t, 'Read only');
      await _advance(t, 5);
      expect(find.textContaining(message), findsOneWidget);
      expect(find.text(fakeCode), findsNothing);
      await _advance(t, 90);
      expect(transport.polls, 1);
      expect(transport.starts, 1);
      await _tap(t, 'Read only');
      expect(find.text(fakeCode), findsOneWidget);
      await _tap(t, 'Cancel');
    });
  }

  testWidgets(
    'invalid codes, timing and success bodies never become display text or credentials',
    (t) async {
      final transport = DeviceTransport();
      var approvals = 0;
      await _show(
        t,
        transport,
        onSession: (_) async {
          approvals++;
        },
      );
      for (final fields in [
        {'interval': 0},
        {'expires_in': -1},
        {'handle': ''},
        {'user_code': 'other.invalid'},
      ]) {
        transport.start = () => deviceStart(fields);
        await _tap(t, 'Read only');
        expect(
          find.textContaining('Could not complete sign-in'),
          findsOneWidget,
        );
        expect(find.textContaining('other.invalid'), findsNothing);
      }
      await _advance(t, 5);
      expect(transport.polls, 0);
      transport.start = null;
      for (final reply in [
        ok({'session_token': ''}),
        _reply(200, 'private-response'),
      ]) {
        transport.poll = () => reply;
        await _tap(t, 'Read only');
        await _advance(t, 5);
        expect(
          find.textContaining('Could not complete sign-in'),
          findsOneWidget,
        );
        expect(find.textContaining('private-response'), findsNothing);
        expect(approvals, 0);
      }
    },
  );

  testWidgets(
    'factory mismatch and other confirmation failures allow only explicit retry',
    (t) async {
      final transport = DeviceTransport(poll: _approved);
      var attempts = 0;
      await _show(
        t,
        transport,
        onSession: (_) async {
          if (++attempts == 1) throw const FactoryIdentityMismatch();
          throw Exception('private-error');
        },
      );
      await _tap(t, 'Read only');
      await _advance(t, 5);
      expect(
        find.text('This is not the factory the code described'),
        findsOneWidget,
      );
      await _advance(t, 30);
      expect(attempts, 1);
      await _tap(t, 'Read only');
      await _advance(t, 5);
      expect(find.textContaining('Could not complete sign-in'), findsOneWidget);
      expect(find.textContaining('private-error'), findsNothing);
      expect(find.text(fakeCode), findsNothing);
      expect(attempts, 2);
    },
  );

  for (final (error, message) in [
    (const SignInRequired(), 'Your sign-in expired. Sign in again.'),
    (const ReadForbidden('private-reason'), 'Not allowed'),
  ]) {
    testWidgets('a refused identity check reports $message', (t) async {
      final transport = DeviceTransport(poll: _approved);
      await _show(t, transport, onSession: (_) async => throw error);
      await _tap(t, 'Read only');
      await _advance(t, 5);
      expect(find.text(message), findsOneWidget);
      expect(find.text('Sign in needed'), findsOneWidget);
      expect(find.text('Read only'), findsOneWidget);
      expect(find.textContaining('private-reason'), findsNothing);
    });
  }

  testWidgets('no polls in the browser, no early or queued polls on return', (
    t,
  ) async {
    final transport = DeviceTransport();
    await _show(t, transport);
    await _tap(t, 'Read only');
    final lifecycle = t.binding.handleAppLifecycleStateChanged;
    lifecycle(AppLifecycleState.inactive);
    await _advance(t, 2);
    lifecycle(AppLifecycleState.resumed);
    await _advance(t, 2);
    expect(transport.polls, 0);
    await _advance(t, 1);
    expect(transport.polls, 1);
    expect(find.text(fakeCode), findsOneWidget);
    lifecycle(AppLifecycleState.paused);
    await _advance(t, 60);
    expect(transport.polls, 1);
    lifecycle(AppLifecycleState.resumed);
    await _advance(t, 0);
    expect(transport.polls, 2);
    await _advance(t, 4);
    expect(transport.polls, 2);
    // Landscape keeps the same code.
    t.view.physicalSize = const Size(844, 390);
    t.view.devicePixelRatio = 1;
    addTearDown(t.view.reset);
    await t.pump();
    expect(find.text(fakeCode), findsOneWidget);
    await _tap(t, 'Cancel');
  });

  testWidgets('a controller picker covering the route pauses the poller', (
    t,
  ) async {
    final transport = DeviceTransport();
    await _show(
      t,
      transport,
      changeController: () {
        unawaited(
          showDialog<void>(
            context: t.element(find.byType(DeviceSignIn)),
            builder: (_) => const AlertDialog(title: Text('Pick a controller')),
          ),
        );
      },
    );
    await _tap(t, 'Read only');
    await _tap(t, 'Factories');
    await _advance(t, 20);
    expect(transport.polls, 0);
    Navigator.pop(t.element(find.byType(AlertDialog)));
    await t.pumpAndSettle();
    expect(transport.polls, 1);
    await _tap(t, 'Cancel');
  });

  testWidgets(
    'a slow poll cannot overlap, and background success waits for return',
    (t) async {
      final pending = Completer<FactoryResponse>();
      final transport = DeviceTransport(poll: () => pending.future);
      var approvals = 0;
      await _show(
        t,
        transport,
        onSession: (_) async {
          approvals++;
        },
      );
      await _tap(t, 'Read only');
      await _advance(t, 5);
      await _advance(t, 90);
      expect(transport.polls, 1);
      final lifecycle = t.binding.handleAppLifecycleStateChanged;
      lifecycle(AppLifecycleState.inactive);
      pending.complete(_approved());
      await _advance(t, 30);
      expect(approvals, 0);
      lifecycle(AppLifecycleState.resumed);
      await _advance(t, 0);
      expect(approvals, 1);
      expect(transport.polls, 1);
    },
  );

  testWidgets('a code expired while paused cannot be polled on resume', (
    t,
  ) async {
    final transport = DeviceTransport(
      start: () => deviceStart({'expires_in': 9}),
    );
    _platform(t);
    await _show(t, transport);
    await _tap(t, 'Read only');
    await _tap(t, 'Copy code');
    t.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
    await _advance(t, 10);
    t.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await _advance(t, 0);
    expect(transport.polls, 0);
    expect(find.textContaining('The code expired'), findsOneWidget);
    expect(find.text(fakeCode), findsNothing);
    expect(find.text('Code copied.'), findsNothing);
    transport.start = null;
    await _tap(t, 'Read only'); // A new code is one tap away.
    expect(find.text(fakeCode), findsOneWidget);
    expect(find.text('Code copied.'), findsNothing);
    await _tap(t, 'Cancel');
  });

  testWidgets(
    'cancelled starts and late results cannot revive a previous attempt',
    (t) async {
      final first = Completer<FactoryResponse>();
      final second = Completer<FactoryResponse>();
      final transport = DeviceTransport(
        start: () => first.future,
        poll: () => second.future,
      );
      var approvals = 0;
      await _show(
        t,
        transport,
        onSession: (_) async {
          approvals++;
        },
      );
      await _tap(t, 'Read only');
      await _tap(t, 'Cancel');
      transport.start = null;
      await _tap(t, 'Read only');
      first.complete(deviceStart({'user_code': 'OLD1-TEST'}));
      await _advance(t, 5);
      expect(find.text(fakeCode), findsOneWidget);
      expect(transport.polls, 1);
      await _tap(t, 'Cancel');
      second.complete(_approved());
      await _advance(t, 20);
      expect(approvals, 0);
      expect(transport.polls, 1);
      expect(find.text('Read only'), findsOneWidget);
    },
  );

  testWidgets('disposing the sign-in screen invalidates an outstanding poll', (
    t,
  ) async {
    final pending = Completer<FactoryResponse>();
    final transport = DeviceTransport(poll: () => pending.future);
    var approvals = 0;
    await _show(
      t,
      transport,
      onSession: (_) async {
        approvals++;
      },
    );
    await _tap(t, 'Read only');
    await _advance(t, 5);
    expect(transport.polls, 1);
    await t.pumpWidget(const SizedBox.shrink());
    pending.complete(_approved());
    await _advance(t, 30);
    expect(approvals, 0);
  });
}
