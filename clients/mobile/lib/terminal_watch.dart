part of 'factory_client.dart';

sealed class TerminalWatchEvent {
  const TerminalWatchEvent();
}

final class TerminalConnected extends TerminalWatchEvent {
  const TerminalConnected();
}

/// Discard the previous pane while the factory rechecks access.
final class TerminalReconnecting extends TerminalWatchEvent {
  const TerminalReconnecting();
}

/// The grid of the pane. The output after it was drawn for this size.
final class TerminalSize extends TerminalWatchEvent {
  const TerminalSize(this.cols, this.rows);
  final int cols, rows;
}

final class TerminalOutput extends TerminalWatchEvent {
  const TerminalOutput(this.text);
  final String text;
}

/// Something to know while the connection stays open. Null clears it.
final class TerminalNotice extends TerminalWatchEvent {
  const TerminalNotice(this.message);
  final String? message;
}

/// The watch is over, and Reconnect cannot help.
final class TerminalStopped extends TerminalWatchEvent {
  const TerminalStopped(this.message, {this.refused = false});
  final String message;

  /// The viewer may no longer see the output.
  final bool refused;
}

final class TerminalWatchUnavailable extends FactoryReadException {
  const TerminalWatchUnavailable()
    : this._('Could not connect to the terminal.');
  const TerminalWatchUnavailable._(this.message);
  final String message;

  @override
  String toString() => message;
}

const _noTerminal = TerminalWatchUnavailable._(
  'No unique live terminal was found for this member.',
);
const _badGrant = TerminalWatchUnavailable._(
  'Could not obtain a read-only terminal grant.',
);
const _relayFailed = TerminalWatchUnavailable._(
  'The terminal connection failed.',
);
const _bridgePath = '/api/v1/agent-bridge';
final _paneId = RegExp(r'^%[0-9]+$');
final _nativeTarget = RegExp(
  r'^[\p{L}\p{N}_-][\p{L}\p{N}_ -]*:[0-9]+\.[0-9]+$',
  unicode: true,
);
final _grantToken = RegExp(r'^[A-Za-z0-9_-]{1,256}$');

String _memberTarget(_Json response, int team, int slot) {
  final rows = _expect<List<Object?>>(response['sessions']);
  _Json? member;
  for (final item in rows) {
    final row = _expect<_Json>(item);
    if (row['status'] != 'active' && row['status'] != 'idle') continue;
    if (row['team_preset_id'] is int &&
        row['team_preset_id'] == team &&
        row['team_slot_id'] is int &&
        row['team_slot_id'] == slot) {
      if (member != null) throw _noTerminal;
      member = row;
    }
  }
  if (member == null) throw _noTerminal;
  final pane = member['pane_id'];
  if (pane is! String || !_paneId.hasMatch(pane)) throw _noTerminal;
  final native = member['tmux_target'];
  final target = native == null || native == '' ? pane : native;
  if (target is! String ||
      (target != pane && !_nativeTarget.hasMatch(target))) {
    throw _noTerminal;
  }
  // The slot may be unique but its physical pane or target claimed by another
  // live row. Never use session/display names to resolve a conflict.
  for (final row in rows.cast<_Json>()) {
    if (identical(row, member) ||
        (row['status'] != 'active' && row['status'] != 'idle'))
      continue;
    if (row['pane_id'] == pane ||
        row['tmux_target'] == target ||
        row['tmux_target'] == pane ||
        row['pane_id'] == target) {
      throw _noTerminal;
    }
  }
  return target;
}

// DevTools can opt the whole isolate into recording HTTP headers and bodies.
// Fail closed instead of disabling someone else's profiler globally.
void _requirePrivateHttp() {
  if (HttpClient.enableTimelineLogging) {
    throw const TerminalWatchUnavailable._(
      'Turn off HTTP timeline logging before watching a terminal.',
    );
  }
}

// WebSocket.connect validates the RFC 6455 handshake and exposes the HTTP
// rejection status, but its default GET follows redirects including headers.
// Give it only the ability to open this exact request, without redirects.
final class _UpgradeClient implements HttpClient {
  _UpgradeClient(this.destination);
  final Uri destination;
  final _client = HttpClient()
    ..connectionTimeout = _readTimeout
    ..findProxy = (_) => 'DIRECT';
  bool _closed = false;

  @override
  Future<HttpClientRequest> openUrl(String method, Uri url) async {
    if (method != 'GET' || url.removeFragment() != destination) {
      throw _relayFailed;
    }
    _requirePrivateHttp();
    final request = await _client.getUrl(destination);
    if (_closed) {
      request.done.ignore();
      request.abort();
      throw _relayFailed;
    }
    request.followRedirects = false;
    return request;
  }

  @override
  void close({bool force = false}) {
    _closed = true;
    _client.close(force: force);
  }

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

final class _ExpiredGrant implements Exception {
  const _ExpiredGrant();
}

final class _TerminalWatch {
  _TerminalWatch(this.client, this.origin, this.team, this.slot) {
    events.onListen = _run;
    events.onPause = () => _output?.pause();
    events.onResume = () => _output?.resume();
    events.onCancel = stop;
  }

  final FactoryClient client;
  final Uri origin;
  final int team;
  final int slot;
  final events = StreamController<TerminalWatchEvent>();
  // Keep the HTTP reads cancellable independently of other screens. Only the
  // short-lived grant crosses into the separate WebSocket transport.
  final _http = _IoTransport();
  _UpgradeClient? _upgrade;
  WebSocket? _socket;
  StreamSubscription<String>? _output;
  Completer<void>? _endRead;
  bool _stopped = false;

  void _requireActive() {
    if (_stopped || client._closed) throw const TerminalWatchUnavailable();
  }

  Future<_Json> _get(Uri base, Uri uri) async {
    void requireReady() {
      _requireActive();
      _requirePrivateHttp();
    }

    requireReady();
    final response = await client._request(
      base,
      uri.path,
      query: uri.hasQuery ? uri.queryParameters : null,
      transport: _http,
      // The watch may have stopped while waiting for the session.
      beforeSend: requireReady,
    );
    _requireActive();
    return FactoryClient._decodeJson(response);
  }

  Future<void> _run() async {
    var failure = const TerminalWatchUnavailable();
    try {
      _requireActive();
      final base = FactoryClient.parseOrigin(origin.toString());
      if (!FactoryClient.allowsRead(base) || team <= 0 || slot <= 0) {
        throw const TerminalWatchUnavailable();
      }
      client._watches.add(this);
      final target = _memberTarget(
        await _get(base, base.replace(path: '$_bridgePath/sessions')),
        team,
        slot,
      );
      for (var attempt = 0; ; attempt++) {
        try {
          failure = _badGrant;
          final grant = await _get(
            base,
            base.replace(
              path: '$_bridgePath/token',
              queryParameters: {'target': target, 'purpose': 'readonly'},
            ),
          );
          final token = grant['token'];
          if (token is! String || !_grantToken.hasMatch(token)) throw _badGrant;
          failure = _relayFailed;
          await _attach(base, target, 'deck-terminal.$token');
          break;
        } on _ExpiredGrant {
          // A ticket HTTP refusal is authoritative and propagates directly.
          // A socket alone can reject a grant, not invalidate the session.
          if (attempt != 0) throw const ReadForbidden(null);
          events.add(const TerminalReconnecting());
        } finally {
          _releaseRelay();
        }
      }
    } catch (error) {
      // Neither codec / I/O exceptions, close reasons, nor relay control frames
      // are user-visible. Only safe read errors and local messages escape.
      if (!_stopped) {
        events.addError(switch (error) {
          TerminalWatchUnavailable() ||
          SignInRequired() ||
          ReadForbidden() ||
          FactoryRateLimited() => error,
          _ => failure,
        });
      }
    } finally {
      client._watches.remove(this);
      stop();
    }
  }

  Future<void> _attach(Uri base, String target, String protocol) async {
    _requireActive();
    final uri = base.replace(
      pathSegments: [
        'api',
        'v1',
        'agent-bridge',
        'sessions',
        target,
        'terminal',
      ],
      queryParameters: {'mode': 'readonly'},
    );
    final upgrade = _upgrade = _UpgradeClient(uri);
    try {
      await WebSocket.connect(
            uri
                // Dart's Uri has no default port for ws/wss. Carry the HTTP
                // port so the SDK reconstructs the exact authorized URL.
                .replace(
                  scheme: uri.scheme == 'https' ? 'wss' : 'ws',
                  port: uri.port,
                )
                .toString(),
            protocols: [protocol],
            headers: {'Origin': base.origin},
            customClient: upgrade,
            compression: CompressionOptions.compressionOff,
          )
          .then((socket) {
            // A timeout or unsubscribe may win while the HTTP socket detaches.
            if (_stopped || !identical(upgrade, _upgrade)) {
              unawaited(socket.close());
              throw _relayFailed;
            }
            _socket = socket;
          })
          .timeout(_readTimeout);
    } on WebSocketException catch (error) {
      if (error.httpStatusCode == HttpStatus.unauthorized) {
        throw const _ExpiredGrant();
      }
      if (error.httpStatusCode == HttpStatus.forbidden) {
        throw const ReadForbidden(null);
      }
      throw _relayFailed;
    }
    _requireActive();
    final socket = _socket!;
    if (socket.protocol != protocol) throw _relayFailed;
    events.add(const TerminalConnected());
    final done = _endRead = Completer<void>();
    final bytes = socket.map<List<int>>((frame) {
      // Only binary frames carry PTY bytes; text is private relay control data.
      if (frame is! List<int> || frame.length > 65536) throw _relayFailed;
      return frame;
    });
    final subscription = _output = const Utf8Decoder(allowMalformed: true)
        .bind(bytes)
        .listen(
          (text) => events.add(TerminalOutput(text)),
          onDone: done.complete,
          onError: (Object _) => done.completeError(_relayFailed),
          cancelOnError: true,
        );
    if (events.isPaused) subscription.pause();
    await done.future;
    _requireActive();
    if (socket.closeCode == 4401) throw const _ExpiredGrant();
    if (socket.closeCode != WebSocketStatus.normalClosure &&
        socket.closeCode != WebSocketStatus.goingAway &&
        socket.closeCode != WebSocketStatus.noStatusReceived)
      throw _relayFailed;
  }

  void _releaseRelay() {
    _upgrade?.close(force: true);
    _upgrade = null;
    final socket = _socket;
    _socket = null;
    if (socket != null) unawaited(socket.close());
    unawaited(_output?.cancel());
    _output = null;
    final done = _endRead;
    _endRead = null;
    if (done != null && !done.isCompleted) done.complete();
  }

  void stop() {
    if (_stopped) return;
    _stopped = true;
    _http.close();
    _releaseRelay();
    unawaited(events.close());
  }
}
