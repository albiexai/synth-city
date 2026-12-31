import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/widgets.dart' show AppLifecycleState;
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/supervisor_keys.dart';
import 'package:synth_mobile/supervisor_screen.dart';

/// A loopback controller: Supervisor reads, tickets and a real WebSocket.
final class _Controller {
  _Controller._(this._server) {
    _server.listen(_handle);
    client = FactoryClient(
      credentialSource: (origin) =>
          PhoneSession(origin, 'synthetic-phone-session'),
    );
  }

  static Future<_Controller> start() async {
    final controller = _Controller._(
      await HttpServer.bind(InternetAddress.loopbackIPv4, 0),
    );
    addTearDown(controller.client.close);
    addTearDown(() => controller._server.close(force: true));
    return controller;
  }

  final HttpServer _server;
  late final FactoryClient client;
  Uri get origin => Uri.parse('http://127.0.0.1:${_server.port}');
  final reads = <HttpRequest>[];
  final upgrades = <HttpRequest>[];
  int _tickets = 0;

  late Future<void> Function(HttpRequest) read = (request) =>
      reply(request, {'token': 'ticket-${++_tickets}'});
  Future<void> Function(WebSocket) serve = (socket) => socket.close(1000);
  bool selectProtocol = true;
  Future<void> Function() beforeUpgrade = () async {};

  Future<void> _handle(HttpRequest request) async {
    if (!WebSocketTransformer.isUpgradeRequest(request)) {
      reads.add(request);
      return read(request);
    }
    upgrades.add(request);
    await beforeUpgrade();
    await serve(
      await WebSocketTransformer.upgrade(
        request,
        protocolSelector: selectProtocol ? (offered) => offered.single : null,
      ),
    );
  }

  static Future<void> reply(
    HttpRequest request,
    Object? body, [
    int status = 200,
  ]) {
    request.response
      ..statusCode = status
      ..headers.contentType = ContentType.json
      ..write(jsonEncode(body));
    return request.response.close();
  }
}

/// Wraps only the terminal upgrade, to act while it is on its way.
final class _Upgrade extends HttpOverrides {
  Future<HttpClientResponse>? answer;
  void Function() onHandOver = () {};

  @override
  HttpClient createHttpClient(SecurityContext? context) =>
      _Client(super.createHttpClient(context), this);
}

final class _Client implements HttpClient {
  _Client(this.real, this.upgrade);
  final HttpClient real;
  final _Upgrade upgrade;

  @override
  Future<HttpClientRequest> getUrl(Uri url) async {
    final request = await real.getUrl(url);
    return url.path.endsWith('/terminal')
        ? _Request(request, upgrade)
        : request;
  }

  @override
  set autoUncompress(bool value) => real.autoUncompress = value;
  @override
  set connectionTimeout(Duration? value) => real.connectionTimeout = value;
  @override
  set findProxy(String Function(Uri)? value) => real.findProxy = value;
  @override
  void close({bool force = false}) => real.close(force: force);
  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

final class _Request implements HttpClientRequest {
  _Request(this.real, this.upgrade);
  final HttpClientRequest real;
  final _Upgrade upgrade;

  @override
  HttpHeaders get headers => real.headers;
  @override
  set followRedirects(bool value) => real.followRedirects = value;
  @override
  Future<HttpClientResponse> close() => upgrade.answer = real.close().then(
    (response) => _Response(response, upgrade),
  );
  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

final class _Response implements HttpClientResponse {
  _Response(this.real, this.upgrade);
  final HttpClientResponse real;
  final _Upgrade upgrade;

  @override
  int get statusCode => real.statusCode;
  @override
  HttpHeaders get headers => real.headers;
  @override
  Future<Socket> detachSocket() {
    // The connection now belongs to the socket. A forced close cannot reach it.
    final socket = real.detachSocket();
    upgrade.onHandOver();
    return socket;
  }

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

void main() {
  late _Controller controller;
  Stream<SupervisorTerminalEvent> watch() =>
      controller.client.watchSupervisor(controller.origin, 7);

  // The Type connection follows the app's lifecycle. The binding would refuse
  // real HTTP, which these tests use.
  final app = TestWidgetsFlutterBinding.ensureInitialized();
  setUp(() async {
    HttpOverrides.global = null;
    app.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    controller = await _Controller.start();
  });

  test('answers ping', () async {
    final answers = <Object?>[];
    controller.serve = (socket) async {
      final incoming = StreamIterator<Object?>(socket);
      socket.add('{"type":"ping"}');
      await incoming.moveNext();
      answers.add(incoming.current);
      await socket.close(1000);
    };

    await watch().drain<void>();

    expect(answers, ['{"type":"pong"}']);
  });

  test(
    'gives each pane size before its screen, never a senseless one',
    () async {
      controller.serve = (socket) async {
        socket.listen((_) {});
        for (final size in [
          {'cols': 100, 'rows': 30},
          {'cols': 0, 'rows': 30},
          {'cols': 100, 'rows': 501},
          {'cols': '100', 'rows': 30},
          {'cols': 80.5, 'rows': 24},
          {'rows': 24},
          {'cols': 500, 'rows': 1},
        ]) {
          socket.add(jsonEncode({'type': 'size', ...size}));
          socket.add(utf8.encode('x'));
        }
        await socket.close(1000);
      };

      final events = await watch().toList();

      expect(
        [
          for (final event in events)
            if (event case SupervisorSize(:final cols, :final rows))
              '${cols}x$rows'
            else if (event case SupervisorOutput(:final text))
              text,
        ],
        ['100x30', 'x', 'x', 'x', 'x', 'x', 'x', '500x1', 'x'],
      );
    },
  );

  test('never sends a binary frame in watch', () async {
    final sent = Completer<List<Object?>>();
    controller.serve = (socket) async {
      sent.complete(socket.toList());
      // One character split over two frames.
      socket.add([65, 0xe2]);
      socket.add([0x82, 0xac]);
      for (final frame in [
        {'type': 'mode', 'readOnly': true},
        {'type': 'writer_busy', 'holder': 'a paste'},
        {'type': 'writer_lost'},
        {'type': 'pane_busy'},
        {'type': 'input_limited'},
        {'type': 'output_unavailable', 'reason': 'pipe_closed'},
        {'type': 'output_available'},
        {'type': 'from_a_newer_controller'},
        {'type': 'ping'},
      ]) {
        socket.add(jsonEncode(frame));
      }
      socket.add('not json');
      await Future<void>.delayed(const Duration(milliseconds: 50));
      await socket.close(1000);
    };

    final events = await watch().toList();

    expect(
      events.whereType<SupervisorOutput>().map((e) => e.text).join(),
      'A€',
    );
    expect(
      events.whereType<SupervisorNotice>().map((e) => (e.kind.name, e.detail)),
      [
        ('mode', null),
        ('writerBusy', 'a paste'),
        ('writerLost', null),
        ('paneBusy', null),
        ('inputLimited', null),
        ('outputUnavailable', 'pipe_closed'),
        ('outputAvailable', null),
      ],
    );
    expect(await sent.future, ['{"type":"pong"}']);
  });

  for (final (name, legacyFrame, accepted, code, reason) in [
    ('a close alone', false, true, 4404, 'supervisor_pane_gone'),
    ('a closed frame, then the close', true, true, 1001, 'output_backlog'),
    ('a refused ticket', true, false, 4401, 'access_ended'),
    ('a reason that is not a code', false, true, 4000, 'free text'),
  ]) {
    test('reads the close code and reason: $name', () async {
      controller.selectProtocol = accepted;
      controller.serve = (socket) async {
        if (!accepted) socket.add(utf8.encode('never shown'));
        if (legacyFrame) {
          socket.add(
            jsonEncode({'type': 'closed', 'code': 1000, 'reason': 'stale'}),
          );
        }
        await socket.close(code, reason);
      };

      final events = await watch().toList();

      expect(events.map((e) => e.runtimeType), [
        if (accepted) SupervisorAttached,
        SupervisorEnded,
      ]);
      final end = events.last as SupervisorEnded;
      expect(
        (end.code, end.reason),
        (code, reason.contains(' ') ? '' : reason),
      );
    });
  }

  test('sends the ticket as subprotocol and uses it once', () async {
    await watch().drain<void>();
    await watch().drain<void>();

    expect(controller.reads.map((r) => r.uri.toString()), [
      '/api/v1/supervisor-sessions/7/terminal-ticket?purpose=watch',
      '/api/v1/supervisor-sessions/7/terminal-ticket?purpose=watch',
    ]);
    expect(
      controller.upgrades.map(
        (r) => (r.uri.toString(), r.headers.value('sec-websocket-protocol')),
      ),
      [
        for (final n in [1, 2])
          (
            '/api/v1/supervisor-sessions/7/terminal?purpose=watch&sizes=1',
            'deck-terminal.ticket-$n',
          ),
      ],
    );
    final socket = controller.upgrades.first;
    expect(socket.headers.value('origin'), controller.origin.origin);
    // The session stays on the ticket read; the socket carries only the ticket.
    expect(socket.headers.value('x-synth-city-user-session'), isNull);
  });

  // Signing out and changing the factory both replace the client's access.
  void signOut() =>
      controller.client.selectAccess((_) => throw const SignInRequired());

  test('drops a late ticket after sign-out', () async {
    final asked = Completer<HttpRequest>();
    final answered = Completer<void>();
    controller.read = (request) async {
      asked.complete(request);
      await answered.future;
      await _Controller.reply(request, {'token': 'late-ticket'});
    };
    final events = watch().toList();
    await asked.future;

    signOut();
    answered.complete();

    expect(await events, isEmpty);
    // Give a wrong client the time to open the socket.
    await Future<void>.delayed(const Duration(milliseconds: 100));
    expect(controller.upgrades, isEmpty);
  });

  test('sign-out ends a pending upgrade at once', () async {
    final asked = Completer<void>();
    final answered = Completer<void>();
    controller.beforeUpgrade = () {
      asked.complete();
      return answered.future;
    };
    final upgrade = _Upgrade();
    final events = HttpOverrides.runWithHttpOverrides(
      () => watch().toList(),
      upgrade,
    );
    await asked.future;
    // The controller has not answered. Only the client can end the request.
    final ended = expectLater(
      upgrade.answer!.timeout(const Duration(seconds: 2)),
      throwsA(isA<HttpException>()),
    );

    signOut();

    await ended;
    expect(await events, isEmpty);
  });

  test('closes a socket handed over after sign-out', () async {
    final closed = Completer<void>();
    controller.serve = (socket) async {
      socket.listen((_) {}, onDone: closed.complete);
    };
    final upgrade = _Upgrade()..onHandOver = signOut;

    final events = await HttpOverrides.runWithHttpOverrides(
      () => watch().toList(),
      upgrade,
    );

    expect(events, isEmpty);
    await closed.future.timeout(const Duration(seconds: 2));
  });

  test('ends a watch after a silent period', () async {
    controller.serve = (socket) async {
      socket.listen((_) {});
    };

    await expectLater(
      controller.client.watchSupervisor(
        controller.origin,
        7,
        silence: const Duration(milliseconds: 200),
      ),
      emitsInOrder([
        isA<SupervisorAttached>(),
        emitsError(isA<TerminalWatchUnavailable>()),
        emitsDone,
      ]),
    );
  });

  test('a frame starts the silent period again', () async {
    controller.serve = (socket) async {
      socket.listen((_) {});
      for (var i = 0; i < 6; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 100));
        socket.add('{"type":"ping"}');
      }
      await socket.close(1000);
    };

    final events = await controller.client
        .watchSupervisor(
          controller.origin,
          7,
          silence: const Duration(milliseconds: 400),
        )
        .toList();

    expect(events.last, isA<SupervisorEnded>());
  });

  test('a silent watch after the snapshot never stayed up', () async {
    controller.serve = (socket) async {
      socket.listen((_) {});
      socket.add(utf8.encode('snapshot'));
    };

    await expectLater(
      controller.client.watchSupervisor(
        controller.origin,
        7,
        silence: const Duration(milliseconds: 200),
      ),
      emitsInOrder([
        isA<SupervisorAttached>(),
        isA<SupervisorOutput>(),
        emitsError(isA<TerminalWatchUnavailable>()),
        emitsDone,
      ]),
    );
  });

  test('a late frame says once that the watch stayed up', () async {
    controller.serve = (socket) async {
      socket.listen((_) {});
      for (var i = 0; i < 8; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 100));
        socket.add('{"type":"ping"}');
      }
      await socket.close(1000);
    };

    final events = await controller.client
        .watchSupervisor(
          controller.origin,
          7,
          silence: const Duration(milliseconds: 400),
        )
        .toList();

    expect(events.whereType<SupervisorStayedUp>(), hasLength(1));
  });

  test('a watch that is left keeps no silence timer', () async {
    const silence = Duration(seconds: 90);
    final timers = <Timer>[];
    controller.serve = (socket) async {
      socket.listen((_) {});
    };

    await runZoned(
      () async {
        final attached = Completer<void>();
        final watch = controller.client
            .watchSupervisor(controller.origin, 7, silence: silence)
            .listen((_) => attached.complete());
        await attached.future.timeout(const Duration(seconds: 2));
        await watch.cancel();
      },
      zoneSpecification: ZoneSpecification(
        createTimer: (self, parent, zone, duration, run) {
          final timer = parent.createTimer(zone, duration, run);
          if (duration == silence) timers.add(timer);
          return timer;
        },
      ),
    );

    expect(timers, isNotEmpty);
    expect(timers.where((timer) => timer.isActive), isEmpty);
  });

  test('comes back in watch', () async {
    var sockets = 0;
    controller.serve = (socket) async {
      socket.listen((_) {});
      if (sockets++ == 0) await socket.close(1001, 'disconnect');
    };

    await keepWatching(watch)
        .where((event) => event is TerminalConnected)
        .take(2)
        .drain<void>()
        .timeout(const Duration(seconds: 5));

    expect(
      [
        for (final read in controller.reads)
          read.uri.queryParameters['purpose'],
      ],
      ['watch', 'watch'],
    );
    expect({
      for (final upgrade in controller.upgrades)
        upgrade.headers.value('sec-websocket-protocol'),
    }, hasLength(2));
    expect(controller.upgrades.map((u) => u.uri.queryParameters['purpose']), [
      'watch',
      'watch',
    ]);
  });

  test('ends on a frame above the controller limit', () async {
    controller.serve = (socket) async {
      socket.add(List.filled(256 * 1024 + 1, 65));
    };

    await expectLater(
      watch(),
      emitsInOrder([
        isA<SupervisorAttached>(),
        emitsError(isA<TerminalWatchUnavailable>()),
        emitsDone,
      ]),
    );
  });

  for (final leave in ['sign-out', 'close', 'leaving the screen']) {
    test('$leave closes the live socket', () async {
      final closed = Completer<void>();
      controller.serve = (socket) async {
        socket.listen((_) {}, onDone: closed.complete);
      };
      final attached = Completer<void>();
      final done = Completer<void>();
      final feed = watch().listen((_) {
        attached.complete();
      }, onDone: done.complete);
      await attached.future;

      switch (leave) {
        case 'sign-out':
          signOut();
        case 'close':
          controller.client.close();
        default:
          await feed.cancel();
      }

      await closed.future.timeout(const Duration(seconds: 2));
      if (leave != 'leaving the screen') await done.future;
    });
  }

  const ask = '{"type":"mode","readOnly":false}';
  const giveBack = '{"type":"mode","readOnly":true}';
  const granted = '{"type":"mode","readOnly":false}';

  // Everything that the controller receives on the Type socket, in order.
  Future<
    ({List<Object?> received, Future<WebSocket> socket, Future<void> closed})
  >
  serveType() async {
    final received = <Object?>[];
    final socket = Completer<WebSocket>();
    final closed = Completer<void>();
    controller.serve = (server) async {
      server.listen(received.add, onDone: closed.complete);
      socket.complete(server);
    };
    return (received: received, socket: socket.future, closed: closed.future);
  }

  Future<void> settle() =>
      Future<void>.delayed(const Duration(milliseconds: 100));

  SupervisorTyping type() =>
      controller.client.typeSupervisor(controller.origin, 7);

  test('opens a new socket for typing', () async {
    final server = await serveType();
    final watching = watch().listen((_) {});
    await server.socket;
    final second = await serveType();
    final typing = type();
    typing.events.listen((_) {});
    await second.socket;
    await settle();

    expect(controller.reads.map((r) => r.uri.query), [
      'purpose=watch',
      'purpose=type',
    ]);
    expect(controller.upgrades.map((r) => r.uri.query), [
      'purpose=watch&sizes=1',
      'purpose=type&sizes=1',
    ]);
    expect(
      controller.upgrades.last.headers.value('sec-websocket-protocol'),
      'deck-terminal.ticket-2',
    );
    expect(second.received, [ask]);
    await watching.cancel();
    typing.release();
  });

  test('sends nothing before the mode is granted', () async {
    final server = await serveType();
    final typing = type();
    final events = <SupervisorTerminalEvent>[];
    typing.events.listen(events.add);
    final socket = await server.socket;
    await settle();

    expect(typing.send([0x61]), isFalse);
    // Neither an answer of "read only" nor a word that is not a bool grants it.
    socket.add('{"type":"mode","readOnly":"false"}');
    await settle();
    expect(typing.send([0x61]), isFalse);
    expect(events.whereType<SupervisorGranted>(), isEmpty);
  });

  test(
    'sends typed bytes as binary after the grant, and gives the pane back',
    () async {
      final server = await serveType();
      final typing = type();
      final events = <SupervisorTerminalEvent>[];
      final done = Completer<void>();
      typing.events.listen(events.add, onDone: done.complete);
      final socket = await server.socket;
      socket.add(granted);
      await settle();

      expect(events.whereType<SupervisorGranted>(), hasLength(1));
      // Text that looks like a control frame stays input.
      expect(typing.send(utf8.encode(giveBack)), isTrue);
      typing.release();
      expect(typing.send([0x61]), isFalse);
      await server.closed;
      await done.future;
      expect(server.received, [ask, utf8.encode(giveBack), giveBack]);
    },
  );

  for (final (name, frame) in [
    ('a refused grant', '{"type":"mode","readOnly":true}'),
    ('a busy writer', '{"type":"writer_busy","holder":"a paste"}'),
    ('a lost writer', '{"type":"writer_lost"}'),
  ]) {
    test('$name ends typing and drops input', () async {
      final server = await serveType();
      final typing = type();
      final events = <SupervisorTerminalEvent>[];
      final done = Completer<void>();
      typing.events.listen(events.add, onDone: done.complete);
      final socket = await server.socket;
      if (name == 'a lost writer') socket.add(granted);
      socket.add(frame);
      await done.future.timeout(const Duration(seconds: 2));

      expect(typing.send([0x61]), isFalse);
      expect(events.whereType<SupervisorNotice>(), hasLength(1));
      await server.closed;
      expect(server.received, [ask, giveBack]);
    });
  }

  for (final leave in [
    'sign-out',
    'a factory change',
    'background',
    'leaving the screen',
  ]) {
    test('$leave releases the pane', () async {
      final server = await serveType();
      final typing = type();
      final feed = typing.events.listen((_) {});
      final socket = await server.socket;
      socket.add(granted);
      await settle();
      expect(typing.send([0x61]), isTrue);

      switch (leave) {
        case 'sign-out':
          signOut();
        case 'a factory change':
          controller.client.selectAccess((_) => null);
        case 'background':
          app.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
        default:
          await feed.cancel();
      }

      expect(typing.send([0x62]), isFalse);
      await server.closed.timeout(const Duration(seconds: 2));
      expect(server.received, [
        ask,
        [0x61],
        giveBack,
      ]);
    });
  }

  test('a grant that arrives in the background is released', () async {
    final server = await serveType();
    final typing = type();
    final events = <SupervisorTerminalEvent>[];
    typing.events.listen(events.add);
    final socket = await server.socket;
    await settle();

    app.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    socket.add(granted);
    await server.closed.timeout(const Duration(seconds: 2));

    expect(events.whereType<SupervisorGranted>(), isEmpty);
    expect(typing.send([0x61]), isFalse);
    expect(server.received, [ask, giveBack]);
  });

  test('a ticket that arrives in the background opens no socket', () async {
    final asked = Completer<HttpRequest>();
    final answered = Completer<void>();
    controller.read = (request) async {
      asked.complete(request);
      await answered.future;
      await _Controller.reply(request, {'token': 'late-ticket'});
    };
    final events = type().events.toList();
    await asked.future;

    app.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    answered.complete();

    expect(await events, isEmpty);
    await settle();
    expect(controller.upgrades, isEmpty);
  });

  test('typing does not start in the background', () async {
    app.handleAppLifecycleStateChanged(AppLifecycleState.inactive);

    expect(await type().events.toList(), isEmpty);
    expect(controller.reads, isEmpty);
  });

  test('typing that was released never starts', () async {
    final typing = type()..release();

    expect(await typing.events.toList(), isEmpty);
    await settle();
    expect(controller.reads, isEmpty);
  });

  test('each key sends its known bytes', () {
    final table = File(
      '../../backend/app/services/supervisor_sessions/pane_input.py',
    ).readAsStringSync();
    // Each key, its bytes, and the line of the controller's table that reads them.
    final keys = {
      SupervisorKey.escape: (
        [0x1b],
        'return [("key", "Escape")] if lone_escape',
      ),
      SupervisorKey.tab: ([0x09], '0x09: "Tab"'),
      SupervisorKey.up: ([0x1b, 0x5b, 0x41], r'b"\x1b[A": "Up"'),
      SupervisorKey.down: ([0x1b, 0x5b, 0x42], r'b"\x1b[B": "Down"'),
      SupervisorKey.right: ([0x1b, 0x5b, 0x43], r'b"\x1b[C": "Right"'),
      SupervisorKey.left: ([0x1b, 0x5b, 0x44], r'b"\x1b[D": "Left"'),
      SupervisorKey.enter: ([0x0d], '0x0D: "Enter"'),
      // C-c is code 3 of the control keys.
      SupervisorKey.interrupt: (
        [0x03],
        'f"C-{chr(code + 96)}" for code in range(1, 27)',
      ),
    };
    expect(keys.keys, SupervisorKey.values);
    for (final MapEntry(key: key, value: (bytes, line)) in keys.entries) {
      expect(key.bytes, bytes, reason: key.label);
      expect(table, contains(line), reason: key.label);
    }
  });

  test('typed text cannot act as a key', () {
    expect(
      typedBytes('a b\n\r\t\x1b[A\x03\x7f\u009bé€'),
      utf8.encode('a b[Aé€'),
    );
  });
}
