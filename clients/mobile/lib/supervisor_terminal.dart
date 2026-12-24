part of 'factory_client.dart';

// The controller queues at most this much output for one viewer.
const _maxSupervisorFrame = 256 * 1024;

sealed class SupervisorTerminalEvent {
  const SupervisorTerminalEvent();
}

final class SupervisorAttached extends SupervisorTerminalEvent {
  const SupervisorAttached();
}

/// A frame arrived a full silent period after the attach. This comes once.
final class SupervisorStayedUp extends SupervisorTerminalEvent {
  const SupervisorStayedUp();
}

final class SupervisorOutput extends SupervisorTerminalEvent {
  const SupervisorOutput(this.text);
  final String text;
}

enum SupervisorNoticeKind {
  mode,
  writerBusy,
  writerLost,
  paneBusy,
  inputLimited,
  outputUnavailable,
  outputAvailable,
}

/// A control frame from the controller. It does not end the terminal.
final class SupervisorNotice extends SupervisorTerminalEvent {
  const SupervisorNotice(this.kind, {this.detail});
  final SupervisorNoticeKind kind;

  /// The holder of a busy writer, or why output is unavailable.
  final String? detail;
}

/// The WebSocket closed. Its code and reason say why.
final class SupervisorEnded extends SupervisorTerminalEvent {
  const SupervisorEnded(this.code, this.reason);
  final int? code;
  final String reason;
}

// An unknown type is ignored. That includes `closed`: the close itself follows.
const _supervisorNotices = {
  'mode': SupervisorNoticeKind.mode,
  'writer_busy': SupervisorNoticeKind.writerBusy,
  'writer_lost': SupervisorNoticeKind.writerLost,
  'pane_busy': SupervisorNoticeKind.paneBusy,
  'input_limited': SupervisorNoticeKind.inputLimited,
  'output_unavailable': SupervisorNoticeKind.outputUnavailable,
  'output_available': SupervisorNoticeKind.outputAvailable,
};

/// One watch connection with one owner. It has no way to send input.
final class _SupervisorWatch {
  _SupervisorWatch(this.client, this.origin, this.id, this.silence) {
    events.onListen = _run;
    events.onCancel = stop;
  }

  final FactoryClient client;
  final Uri origin;
  final int id;

  /// The controller sends a ping every 20 seconds. A connection with no frame
  /// for this long is dead. One with a frame this late has stayed up.
  final Duration silence;
  Timer? _quiet;
  final events = StreamController<SupervisorTerminalEvent>();
  _UpgradeClient? _upgrade;
  WebSocket? _socket;
  StreamSubscription<dynamic>? _frames;
  Completer<void>? _end;
  bool _stopped = false;

  Future<void> _run() async {
    try {
      final base = FactoryClient.parseOrigin(origin.toString());
      client._supervisorWatches.add(this);
      final ticket = await client.supervisorTicket(
        base,
        id,
        purpose: SupervisorPurpose.watch,
      );
      // The ticket can arrive after its owner left. Drop it.
      if (_stopped) return;
      await _attach(base, ticket.protocol);
    } catch (error) {
      // Socket errors can carry private detail. Only safe read errors escape.
      if (!_stopped) {
        events.addError(error is FactoryReadException ? error : _relayFailed);
      }
    } finally {
      client._supervisorWatches.remove(this);
      stop();
    }
  }

  Future<void> _attach(Uri base, String protocol) async {
    final uri = base.replace(
      path: '$_supervisorPath/$id/terminal',
      queryParameters: {'purpose': SupervisorPurpose.watch.name},
    );
    final upgrade = _upgrade = _UpgradeClient(uri);
    final socket =
        await WebSocket.connect(
              uri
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
              if (_stopped) {
                unawaited(socket.close());
                throw _relayFailed;
              }
              return _socket = socket;
            })
            .timeout(_readTimeout);
    // The controller accepts a refused ticket without the subprotocol, and
    // then closes. Nothing from such a socket is shown.
    final accepted = socket.protocol == protocol;
    if (accepted) events.add(const SupervisorAttached());
    final output = const Utf8Decoder(
      allowMalformed: true,
    ).startChunkedConversion(_SupervisorText(events));
    final end = _end = Completer<void>();
    void fail() {
      if (!end.isCompleted) end.completeError(_relayFailed);
    }

    void heard() {
      _quiet?.cancel();
      _quiet = Timer(silence, fail);
    }

    if (accepted) heard();
    final up = Stopwatch()..start();
    var stayedUp = false;
    _frames = socket.listen(
      (Object? frame) {
        if (!accepted) return;
        heard();
        if (!stayedUp && up.elapsed >= silence) {
          stayedUp = true;
          events.add(const SupervisorStayedUp());
        }
        if (frame is String) {
          _control(socket, frame);
        } else if (frame is List<int> && frame.length <= _maxSupervisorFrame) {
          output.add(frame);
        } else {
          fail();
        }
      },
      onDone: () {
        if (!end.isCompleted) end.complete();
      },
      onError: (Object _) => fail(),
      cancelOnError: true,
    );
    await (accepted ? end.future : end.future.timeout(_readTimeout));
    if (_stopped) return;
    final reason = socket.closeReason ?? '';
    events.add(
      SupervisorEnded(
        socket.closeCode,
        FactoryResponse._code.hasMatch(reason) ? reason : '',
      ),
    );
  }

  void _control(WebSocket socket, String frame) {
    final Object? value;
    try {
      value = jsonDecode(frame);
    } on FormatException {
      return;
    }
    if (value case {'type': final String type}) {
      if (type == 'ping') {
        // Without an answer the controller closes the socket after 60 seconds.
        socket.add('{"type":"pong"}');
        return;
      }
      final kind = _supervisorNotices[type];
      if (kind == null) return;
      final detail = value['holder'] ?? value['reason'];
      events.add(
        SupervisorNotice(kind, detail: detail is String ? detail : null),
      );
    }
  }

  void stop() {
    if (_stopped) return;
    _stopped = true;
    _quiet?.cancel();
    _upgrade?.close(force: true);
    unawaited(_frames?.cancel());
    unawaited(_socket?.close());
    final end = _end;
    if (end != null && !end.isCompleted) end.complete();
    unawaited(events.close());
  }
}

final class _SupervisorText implements Sink<String> {
  _SupervisorText(this.events);
  final StreamController<SupervisorTerminalEvent> events;

  @override
  void add(String text) {
    if (text.isNotEmpty && !events.isClosed) events.add(SupervisorOutput(text));
  }

  @override
  void close() {}
}
