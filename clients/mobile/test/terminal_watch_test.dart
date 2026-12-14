import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

const _target = 'Équipe agent:1.2';
const _member = {
  'pane_id': '%8',
  'tmux_target': _target,
  'team_preset_id': 2,
  'team_slot_id': 4,
  'status': 'idle',
  'session_name': 'display name only',
};
const _bridge = '/api/v1/agent-bridge';
const _secret = 'private-controller-detail';
const _session = 'synthetic-phone-session';

// Assert on booleans so even failed expectations cannot print credentials.
void _expectHeader(HttpRequest request, String name, String? expected) {
  final values = request.headers[name];
  expect(
    expected == null
        ? values == null
        : values != null && values.length == 1 && values.single == expected,
    isTrue,
    reason: 'Unexpected $name header',
  );
}

typedef _Handler = FutureOr<void> Function(HttpRequest request);

final class _Relay {
  _Relay(this.server) {
    server.listen((request) async {
      requests.add(request);
      if (request.uri.path == '$_bridge/sessions') {
        listings++;
        await listing(request);
      } else if (request.uri.path == '$_bridge/token') {
        grants++;
        await grant(request);
      } else if (WebSocketTransformer.isUpgradeRequest(request)) {
        upgrades++;
        await upgrade(request);
      } else {
        await reject(request, 404);
      }
    });
  }

  final HttpServer server;
  Uri get origin => Uri.parse('http://127.0.0.1:${server.port}');
  final requests = <HttpRequest>[];
  int listings = 0, grants = 0, upgrades = 0;
  List<Object?> rows = [_member];
  late _Handler listing = (r) => json(r, {'sessions': rows});
  late _Handler grant = (r) => json(r, {'token': 'grant-$grants'});
  late _Handler upgrade = (r) async {
    final ws = await accept(r);
    ws.add(utf8.encode('attached'));
    await ws.close(WebSocketStatus.normalClosure);
  };

  void expectCredentials({bool signedIn = true}) {
    for (final request in requests) {
      final socket = WebSocketTransformer.isUpgradeRequest(request);
      _expectHeader(
        request,
        'x-synth-city-user-session',
        signedIn && !socket ? _session : null,
      );
      _expectHeader(request, 'authorization', null);
      _expectHeader(request, 'cookie', null);
      _expectHeader(request, 'x-synth-city-operator-token', null);
      expect(request.uri.toString().contains(_session), isFalse);
    }
  }

  static Future<WebSocket> accept(HttpRequest request) =>
      WebSocketTransformer.upgrade(request, protocolSelector: (p) => p.single);

  static Future<void> json(HttpRequest r, Object value) {
    r.response.headers
      ..contentType = ContentType.json
      ..add(HttpHeaders.setCookieHeader, 'controller=private; Path=/');
    r.response.write(jsonEncode(value));
    return r.response.close();
  }

  static Future<void> reject(HttpRequest r, int status) {
    r.response.statusCode = status;
    r.response.write(_secret);
    return r.response.close();
  }
}

// Map only the final network hop. WebSocket.connect and the production
// exact-destination check still see the logical controller URL.
final class _RelayOverrides extends HttpOverrides {
  _RelayOverrides(this.origin, this.relay);
  final Uri origin;
  final Uri relay;

  @override
  HttpClient createHttpClient(SecurityContext? context) =>
      _RelayClient(super.createHttpClient(context), origin, relay);
}

final class _RelayClient implements HttpClient {
  _RelayClient(this.client, this.origin, this.relay);
  final HttpClient client;
  final Uri origin;
  final Uri relay;

  @override
  Future<HttpClientRequest> getUrl(Uri url) {
    if (url.origin != origin.origin) throw StateError('Unexpected origin');
    return client.getUrl(
      url.replace(scheme: relay.scheme, host: relay.host, port: relay.port),
    );
  }

  @override
  set autoUncompress(bool value) => client.autoUncompress = value;
  @override
  set connectionTimeout(Duration? value) => client.connectionTimeout = value;
  @override
  set findProxy(String Function(Uri)? value) => client.findProxy = value;
  @override
  void close({bool force = false}) => client.close(force: force);
  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

void main() {
  late _Relay relay;
  late FactoryClient client;
  late int credentialLookups;
  late bool signedIn;
  Stream<TerminalWatchEvent> watch() =>
      client.watchTerminal(relay.origin, teamId: 2, slotId: 4);

  setUp(() async {
    relay = _Relay(await HttpServer.bind(InternetAddress.loopbackIPv4, 0));
    credentialLookups = 0;
    signedIn = true;
    client = FactoryClient(
      credentialSource: (origin) {
        credentialLookups++;
        return signedIn ? PhoneSession(origin, _session) : null;
      },
    );
    addTearDown(() => relay.server.close(force: true));
    addTearDown(client.close);
  });

  for (final address in [
    'https://controller.invalid',
    'https://controller.invalid:8443',
    'http://127.0.0.1',
  ]) {
    test('attaches read-only at the effective port of $address', () async {
      final origin = Uri.parse(address);
      final events = await HttpOverrides.runWithHttpOverrides(
        () => client.watchTerminal(origin, teamId: 2, slotId: 4).toList(),
        _RelayOverrides(origin, relay.origin),
      );
      expect(events.first, isA<TerminalConnected>());
      expect(events.whereType<TerminalOutput>().map((e) => e.text), [
        'attached',
      ]);
      final [_, grant, socket] = relay.requests;
      expect(grant.uri.queryParameters['purpose'], 'readonly');
      expect(socket.uri.queryParameters['mode'], 'readonly');
      _expectHeader(socket, 'origin', origin.origin);
      _expectHeader(socket, 'sec-websocket-protocol', 'deck-terminal.grant-1');
      relay.expectCredentials();
      expect(credentialLookups, 2);
    });
  }

  test(
    'watches the exact member anonymously, decodes split UTF-8, sends nothing',
    () async {
      signedIn = false;
      relay.rows = [
        {
          ..._member,
          'team_preset_id': 7,
          'pane_id': '%5',
          'tmux_target': 'other:2.1',
        },
        {
          ..._member,
          'team_slot_id': 3,
          'pane_id': '%6',
          'tmux_target': 'other:2.0',
        },
        {..._member, 'status': 'stopped'},
        _member,
      ];
      final received = Completer<List<dynamic>>();
      relay.upgrade = (r) async {
        final ws = await _Relay.accept(r);
        received.complete(ws.toList());
        ws.add([65, 0xe2]);
        ws.add([0x82]);
        ws.add([0xac, 66]);
        await ws.close(WebSocketStatus.normalClosure);
      };
      final events = await watch().toList();
      expect(events.first, isA<TerminalConnected>());
      expect(
        events.whereType<TerminalOutput>().map((e) => e.text).join(),
        'A€B',
      );
      expect(await received.future, isEmpty);
      expect(credentialLookups, 2);
      expect(relay.requests.map((r) => r.method), ['GET', 'GET', 'GET']);
      relay.expectCredentials(signedIn: false);
      final [listing, grant, socket] = relay.requests;
      expect(listing.uri.toString(), '$_bridge/sessions');
      expect(grant.uri.path, '$_bridge/token');
      expect(grant.uri.queryParametersAll, {
        'target': [_target],
        'purpose': ['readonly'],
      });
      expect(socket.uri.pathSegments, [
        'api',
        'v1',
        'agent-bridge',
        'sessions',
        _target,
        'terminal',
      ]);
      expect(socket.uri.queryParametersAll, {
        'mode': ['readonly'],
      });
      _expectHeader(socket, 'sec-websocket-protocol', 'deck-terminal.grant-1');
      _expectHeader(socket, 'origin', relay.origin.origin);
      _expectHeader(socket, 'sec-websocket-extensions', null);
    },
  );

  test(
    'falls back only to a valid pane id when no native target exists',
    () async {
      relay.rows = [
        {..._member, 'tmux_target': null, 'status': 'active'},
      ];
      await watch().drain<void>();
      expect(relay.requests[1].uri.queryParameters['target'], '%8');
      expect(relay.requests[2].uri.pathSegments[4], '%8');
    },
  );

  test(
    'no grant for missing, ambiguous, malformed or inactive bindings',
    () async {
      for (final rows in <List<Object?>>[
        [],
        [
          {..._member, 'status': 'ended'},
        ],
        [
          {..._member, 'team_preset_id': 2.0},
        ],
        [
          {..._member, 'team_slot_id': '4'},
        ],
        [
          {..._member, 'pane_id': 'unsafe'},
        ],
        [
          {..._member, 'tmux_target': '%99'},
        ],
        [
          {..._member, 'tmux_target': '../token'},
        ],
        [
          {..._member, 'tmux_target': 'native:1.2\u202e'},
        ],
        [_member, _member],
        [
          _member,
          {..._member, 'pane_id': '%1', 'tmux_target': 'other:1.1'},
        ],
        [
          _member,
          {..._member, 'team_slot_id': 5},
        ],
        [
          _member,
          {..._member, 'team_slot_id': 5, 'pane_id': '%9'},
        ],
        [
          _member,
          {..._member, 'team_slot_id': 5, 'tmux_target': null},
        ],
      ]) {
        relay.rows = rows;
        await expectLater(watch(), emitsError(isA<TerminalWatchUnavailable>()));
      }
      expect(relay.grants, 0);
      expect(relay.upgrades, 0);
    },
  );

  test(
    'does not request a grant with HTTP timeline recording enabled',
    () async {
      final previous = HttpClient.enableTimelineLogging;
      addTearDown(() => HttpClient.enableTimelineLogging = previous);
      relay.listing = (r) {
        HttpClient.enableTimelineLogging = true;
        return _Relay.json(r, {
          'sessions': [_member],
        });
      };
      await expectLater(watch(), emitsError(isA<TerminalWatchUnavailable>()));
      expect(relay.grants, 0);
      expect(relay.upgrades, 0);
    },
  );

  test('validates origin and member identity before network setup', () async {
    for (final origin in [
      Uri.parse('http://localhost:${relay.server.port}'),
      relay.origin.replace(userInfo: 'secret'),
      relay.origin.replace(query: 'private=1'),
      relay.origin.replace(path: '/not-an-origin'),
    ]) {
      await expectLater(
        client.watchTerminal(origin, teamId: 2, slotId: 4),
        emitsError(isA<TerminalWatchUnavailable>()),
      );
    }
    await expectLater(
      client.watchTerminal(relay.origin, teamId: 2, slotId: 0),
      emitsError(isA<TerminalWatchUnavailable>()),
    );
    expect(credentialLookups, 0);
    expect(relay.requests, isEmpty);
  });

  test(
    'rechecks privacy after waiting for credentials, even anonymously',
    () async {
      final previous = HttpClient.enableTimelineLogging;
      addTearDown(() => HttpClient.enableTimelineLogging = previous);
      final delayed = FactoryClient(
        credentialSource: (_) async {
          HttpClient.enableTimelineLogging = true;
          return null;
        },
      );
      addTearDown(delayed.close);
      await expectLater(
        delayed.watchTerminal(relay.origin, teamId: 2, slotId: 4),
        emitsError(isA<TerminalWatchUnavailable>()),
      );
      expect(relay.requests.isEmpty, isTrue);
    },
  );

  for (final phase in ['listing', 'grant', 'upgrade']) {
    test('$phase 403 is a local refusal without renewal', () async {
      Future<void> refuse(HttpRequest r) {
        r.response.statusCode = HttpStatus.forbidden;
        return _Relay.json(r, {
          'detail': {'code': 'admin_required', 'message': _secret},
        });
      }

      switch (phase) {
        case 'listing':
          relay.listing = refuse;
        case 'grant':
          relay.grant = refuse;
        case 'upgrade':
          relay.upgrade = refuse;
      }
      await expectLater(
        watch(),
        emitsInOrder([
          emitsError(
            isA<ReadForbidden>()
                .having(
                  (e) => e.code,
                  'code',
                  phase == 'upgrade' ? null : 'admin_required',
                )
                .having((e) => e.message, 'message', isNot(contains(_secret))),
          ),
          emitsDone,
        ]),
      );
      expect(credentialLookups, phase == 'listing' ? 1 : 2);
      relay.expectCredentials();
      expect(relay.listings, 1);
      expect(relay.grants, phase == 'listing' ? 0 : 1);
      expect(relay.upgrades, phase == 'upgrade' ? 1 : 0);
    });

    test(
      'never follows $phase redirects, including to a second origin',
      () async {
        final other = _Relay(
          await HttpServer.bind(InternetAddress.loopbackIPv4, 0),
        );
        addTearDown(() => other.server.close(force: true));
        Future<void> redirect(HttpRequest r) =>
            r.response.redirect(other.origin.replace(path: '/leak'));
        switch (phase) {
          case 'listing':
            relay.listing = redirect;
          case 'grant':
            relay.grant = redirect;
          case 'upgrade':
            relay.upgrade = redirect;
        }
        await expectLater(watch(), emitsError(isA<TerminalWatchUnavailable>()));
        expect(other.requests, isEmpty);
        expect(relay.grants, phase == 'listing' ? 0 : 1);
        expect(relay.upgrades, phase == 'upgrade' ? 1 : 0);
      },
    );
  }

  for (final phase in ['listing', 'grant']) {
    test('$phase 401 requires sign-in without grant renewal', () async {
      Future<void> refuse(HttpRequest r) => _Relay.reject(r, 401);
      if (phase == 'listing') {
        relay.listing = refuse;
      } else {
        relay.grant = refuse;
      }
      await expectLater(
        watch(),
        emitsInOrder([emitsError(isA<SignInRequired>()), emitsDone]),
      );
      expect(relay.listings, 1);
      expect(relay.grants, phase == 'listing' ? 0 : 1);
      expect(relay.upgrades, 0);
      relay.expectCredentials();
    });
  }

  for (final status in [401, 403]) {
    test('live 4401 ends with $status from the renewed ticket', () async {
      final issue = relay.grant;
      relay.grant = (r) =>
          relay.grants == 1 ? issue(r) : _Relay.reject(r, status);
      relay.upgrade = (r) async {
        final socket = await _Relay.accept(r);
        socket.add(utf8.encode('streaming'));
        await socket.close(4401, _secret);
      };
      await expectLater(
        watch(),
        emitsInOrder([
          isA<TerminalConnected>(),
          isA<TerminalOutput>().having((e) => e.text, 'text', 'streaming'),
          isA<TerminalReconnecting>(),
          emitsError(
            status == 401 ? isA<SignInRequired>() : isA<ReadForbidden>(),
          ),
          emitsDone,
        ]),
      );
      expect(relay.listings, 1);
      expect(relay.grants, 2);
      expect(relay.upgrades, 1);
      expect(credentialLookups, 3);
      relay.expectCredentials();
      for (final request in relay.requests.where(
        (r) => r.uri.path == '$_bridge/token',
      )) {
        expect(request.uri.queryParameters, {
          'target': _target,
          'purpose': 'readonly',
        });
      }
    });
  }

  for (final phase in ['upgrade', 'live']) {
    for (final alwaysExpired in [false, true]) {
      test(
        '$phase expiry renews exactly once (persistent=$alwaysExpired)',
        () async {
          final normal = relay.upgrade;
          relay.upgrade = (r) async {
            _expectHeader(
              r,
              'sec-websocket-protocol',
              'deck-terminal.grant-${relay.grants}',
            );
            if (!alwaysExpired && relay.upgrades == 2) {
              await normal(r);
            } else if (phase == 'upgrade') {
              await _Relay.reject(r, 401);
            } else {
              await (await _Relay.accept(r)).close(4401, _secret);
            }
          };
          if (alwaysExpired) {
            await expectLater(
              watch().drain<void>(),
              throwsA(isA<ReadForbidden>()),
            );
          } else {
            final output = (await watch().toList()).whereType<TerminalOutput>();
            expect(output.map((e) => e.text), ['attached']);
          }
          expect(relay.listings, 1);
          expect(relay.grants, 2);
          expect(relay.upgrades, 2);
          relay.expectCredentials();
        },
      );
    }
  }

  test('never forwards or retries unsafe grants', () async {
    for (final token in [
      null,
      '',
      'secret token',
      'injected\r\nheader',
      'x' * 257,
    ]) {
      relay.grant = (r) => _Relay.json(r, {'token': token, 'detail': _secret});
      await expectLater(watch(), emitsError(isA<TerminalWatchUnavailable>()));
    }
    expect(relay.grants, 5);
    expect(relay.upgrades, 0);
  });

  test('requires subprotocol echo before reporting connected', () async {
    relay.upgrade = (r) async {
      final ws = await WebSocketTransformer.upgrade(r);
      await ws.close();
    };
    await expectLater(watch(), emitsError(isA<TerminalWatchUnavailable>()));
    expect(relay.grants, 1);
  });

  for (final failure in ['control', 'oversize', '4403']) {
    test('redacts $failure failure and does not reconnect', () async {
      relay.upgrade = (r) async {
        final ws = await _Relay.accept(r);
        if (failure == 'control')
          ws.add(jsonEncode({'type': 'error', 'message': _secret}));
        if (failure == 'oversize') ws.add(List.filled(65537, 65));
        await ws.close(
          failure == '4403' ? 4403 : WebSocketStatus.normalClosure,
          _secret,
        );
      };
      await expectLater(
        watch(),
        emitsInOrder([
          isA<TerminalConnected>(),
          emitsError(
            isA<TerminalWatchUnavailable>().having(
              (e) => e.message,
              'message',
              isNot(contains(_secret)),
            ),
          ),
          emitsDone,
        ]),
      );
      expect(relay.grants, 1);
      expect(relay.upgrades, 1);
    });
  }

  for (final phase in ['listing', 'grant']) {
    test(
      '$phase 429 shares its origin cooldown with all factory reads',
      () async {
        Future<void> limited(HttpRequest r) {
          r.response.headers.set(HttpHeaders.retryAfterHeader, '60');
          return _Relay.reject(r, 429);
        }

        if (phase == 'listing') {
          relay.listing = limited;
        } else {
          relay.grant = limited;
        }
        await expectLater(watch(), emitsError(isA<FactoryRateLimited>()));
        await expectLater(
          client.teams(relay.origin),
          throwsA(isA<FactoryRateLimited>()),
        );
        await expectLater(watch(), emitsError(isA<FactoryRateLimited>()));
        expect(credentialLookups, phase == 'listing' ? 1 : 2);
        expect(relay.listings, 1);
        expect(relay.grants, phase == 'listing' ? 0 : 1);
        expect(relay.upgrades, 0);
      },
    );
  }

  for (final phase in ['listing', 'grant', 'upgrade', 'live']) {
    for (final closeClient in [false, true]) {
      test(
        'stops $phase promptly on ${closeClient ? 'client close' : 'unsubscribe'}',
        () async {
          final reached = Completer<void>();
          final disconnected = Completer<void>();
          Future<void> hold(HttpRequest r) async {
            final socket = await r.response.detachSocket(writeHeaders: false);
            reached.complete();
            await socket.drain<void>();
            socket.destroy();
            disconnected.complete();
          }

          switch (phase) {
            case 'listing':
              relay.listing = hold;
            case 'grant':
              relay.grant = hold;
            case 'upgrade':
              relay.upgrade = hold;
            case 'live':
              relay.upgrade = (r) async {
                final ws = await _Relay.accept(r);
                final messages = await ws.toList();
                expect(messages, isEmpty);
                disconnected.complete();
              };
          }
          final ended = Completer<void>();
          final sub = watch().listen((event) {
            if (event is TerminalConnected) reached.complete();
          }, onDone: ended.complete);
          await reached.future.timeout(const Duration(seconds: 3));
          if (closeClient) {
            client.close();
            await ended.future.timeout(const Duration(seconds: 3));
          } else {
            await sub.cancel().timeout(const Duration(seconds: 3));
          }
          await disconnected.future.timeout(const Duration(seconds: 3));
          expect(relay.grants, phase == 'listing' ? 0 : 1);
          expect(relay.upgrades, phase == 'upgrade' || phase == 'live' ? 1 : 0);
        },
      );
    }
  }
}
