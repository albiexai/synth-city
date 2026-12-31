import 'dart:async';

import 'package:flutter/widgets.dart';

import 'factory_client.dart';
import 'supervisor_card.dart';
import 'supervisor_keys.dart';
import 'terminal_screen.dart';

const _delays = [1, 2, 5, 10, 30]; // seconds

/// The parts of a Type connection that the screen uses.
typedef TypingLink = ({
  Stream<SupervisorTerminalEvent> events,
  bool Function(List<int> bytes) send,
});

enum _Step { watching, asking, typing }

/// Typing on one Supervisor screen. The screen's feed owns the connection:
/// what ends the feed also ends typing.
final class SupervisorDesk extends TerminalDesk {
  SupervisorDesk(this._open, {required this.signInAgain});
  final TypingLink Function() _open;
  final VoidCallback signInAgain;
  _Step _step = _Step.watching;
  String? _message;
  bool _refused = false; // The factory says that this sign-in cannot control.
  VoidCallback? _type;
  VoidCallback? _stop;
  bool Function(List<int>)? _send;

  void _set(_Step step, [String? message]) {
    _step = step;
    _message = message;
    notifyListeners();
  }

  bool _input(List<int> bytes) {
    final sent = _send?.call(bytes) ?? false;
    _set(_step, sent ? null : 'Not sent. The input was dropped.');
    if (sent) onInput?.call();
    return sent;
  }

  @override
  bool get typing => _step == _Step.typing;

  @override
  void dismiss() {
    if (_step == _Step.watching) _message = null;
  }

  @override
  Widget? controls({required bool fullscreen}) {
    final watching = _step == _Step.watching;
    // Full screen has no buttons to watch with, but it keeps why typing ended.
    if (watching && fullscreen) {
      return _message == null ? null : SupervisorControls(message: _message);
    }
    return SupervisorControls(
      message: _step == _Step.asking ? 'Asking for the pane.' : _message,
      onType: watching && !_refused ? _type : null,
      onSignIn: watching && _refused ? signInAgain : null,
      onSend: typing ? _input : null,
      onNote: (note) => _set(_step, note),
      onStop: watching ? null : _stop,
    );
  }
}

/// Only an owner whose phone session allows control can type.
SupervisorDesk? deskFor(
  PhoneControl? control,
  SupervisorRole role,
  TypingLink Function() open,
) => control != null && control.allowed == true && role == SupervisorRole.type
    ? SupervisorDesk(open, signInAgain: control.signInAgain)
    : null;

void openSupervisorWatch(
  BuildContext context, {
  required FactoryClient client,
  required Uri origin,
  required SupervisorSession session,
  required VoidCallback onSignInRequired,
}) {
  final desk = deskFor(
    context.getInheritedWidgetOfExactType<PhoneControl>(),
    session.role,
    () {
      final typing = client.typeSupervisor(origin, session.id);
      return (events: typing.events, send: typing.send);
    },
  );
  pushTerminal(
    context,
    TerminalScreen(
      memberName: 'Supervisor',
      connect: () =>
          keepWatching(() => client.watchSupervisor(origin, session.id), desk),
      desk: desk,
      onSignInRequired: onSignInRequired,
    ),
  );
}

/// Watch, and connect again after a lost connection. Each connection is a new
/// watch with a new ticket. The stream closes after the last delay, so that the
/// screen offers Reconnect.
Stream<TerminalWatchEvent> keepWatching(
  Stream<SupervisorTerminalEvent> Function() open, [
  SupervisorDesk? desk,
]) {
  late final StreamController<TerminalWatchEvent> out;
  late final void Function() connect;
  StreamSubscription<SupervisorTerminalEvent>? feed;
  Timer? wait;
  var failures = 0;

  void drop() {
    wait?.cancel();
    feed?.cancel().ignore();
    feed = null;
    desk?._step = _Step.watching;
  }

  void stop(String message, {bool refused = false}) {
    drop();
    out.add(TerminalStopped(message, refused: refused));
    unawaited(out.close());
  }

  void retry() {
    drop();
    if (failures == _delays.length) {
      unawaited(out.close());
      return;
    }
    out.add(const TerminalReconnecting());
    wait = Timer(Duration(seconds: _delays[failures++]), connect);
  }

  // The ends that no new connection can help.
  bool over(int? code) {
    final message = switch (code) {
      4401 => 'Your access to this terminal ended.',
      4403 => 'The controller refused this connection.',
      4404 => 'The Supervisor terminal has ended.',
      _ => null,
    };
    if (message != null) stop(message, refused: code != 4404);
    return message != null;
  }

  bool signInEnds(Object error) {
    switch (error) {
      case SignInRequired():
        drop();
        out.addError(error);
        unawaited(out.close());
      case SupervisorNeedsSignIn():
        stop(
          'Turn on sign-in on the controller. Then sign in on this phone.',
          refused: true,
        );
      default:
        return false;
    }
    return true;
  }

  void watchAgain(String why) {
    drop();
    desk!._set(_Step.watching, '$why Unsent text was dropped.');
    out.add(const TerminalReconnecting());
    connect();
  }

  // The watch closes before the Type connection asks for the pane.
  void type() {
    drop();
    out.add(const TerminalReconnecting());
    final link = desk!._open();
    desk._send = link.send;
    desk._set(_Step.asking);
    feed = link.events.listen(
      (event) {
        switch (event) {
          case SupervisorAttached():
            out.add(const TerminalConnected());
          case SupervisorGranted():
            desk._set(_Step.typing);
          case SupervisorStayedUp():
            failures = 0;
          case SupervisorSize(:final cols, :final rows):
            out.add(TerminalSize(cols, rows));
          case SupervisorOutput(:final text):
            out.add(TerminalOutput(text));
          case SupervisorNotice(
            kind: SupervisorNoticeKind.writerBusy,
            :final detail,
          ):
            watchAgain('The pane is in use by ${detail ?? 'another writer'}.');
          case SupervisorNotice(kind: SupervisorNoticeKind.writerLost):
            watchAgain('Someone else took over typing.');
          case SupervisorNotice(kind: SupervisorNoticeKind.mode):
            watchAgain('Typing was not allowed.');
          case SupervisorNotice(kind: SupervisorNoticeKind.paneBusy):
            desk._set(
              desk._step,
              'The pane is in copy mode. That input was not delivered.',
            );
          case SupervisorNotice(kind: SupervisorNoticeKind.inputLimited):
            desk._set(
              desk._step,
              'Too much input. Some of it was not delivered.',
            );
          case SupervisorNotice(:final kind, :final detail):
            out.add(TerminalNotice(_noticeText(kind, detail)));
          case SupervisorEnded(:final code):
            if (!over(code)) watchAgain('The typing connection was lost.');
        }
      },
      onError: (Object error) {
        if (signInEnds(error)) return;
        if (error case ReadForbidden(code: 'supervisor_control_required')) {
          desk._refused = true;
          watchAgain('This sign-in cannot control the Supervisor.');
        } else {
          watchAgain('Typing could not continue.');
        }
      },
      onDone: () => stop('The watch stopped.'),
    );
  }

  connect = () {
    feed = open().listen(
      (event) {
        switch (event) {
          case SupervisorAttached():
            out.add(const TerminalConnected());
          case SupervisorGranted():
            break; // A watch never asks for the pane.
          case SupervisorStayedUp():
            failures = 0;
          case SupervisorSize(:final cols, :final rows):
            out.add(TerminalSize(cols, rows));
          case SupervisorOutput(:final text):
            out.add(TerminalOutput(text));
          case SupervisorNotice(kind: SupervisorNoticeKind.mode):
            break; // It only answers a request to type.
          case SupervisorNotice(:final kind, :final detail):
            out.add(TerminalNotice(_noticeText(kind, detail)));
          case SupervisorEnded(:final code):
            if (!over(code)) retry();
        }
      },
      onError: (Object error) {
        if (signInEnds(error)) return;
        if (error is ReadForbidden) {
          stop('You can no longer watch this Supervisor.', refused: true);
        } else {
          retry();
        }
      },
      // Only the app ends a watch with no event: sign-out or a new factory.
      onDone: () => stop('The watch stopped.'),
    );
  };

  out = StreamController<TerminalWatchEvent>(
    onListen: () {
      desk
        ?.._message = null
        .._type = type
        .._stop = () => watchAgain('Typing stopped.');
      connect();
    },
    onCancel: drop,
  );
  return out.stream;
}

String? _noticeText(SupervisorNoticeKind kind, String? detail) =>
    switch (kind) {
      SupervisorNoticeKind.outputUnavailable => switch (detail) {
        'pipe_closed' => 'Output is unavailable. The output pipe closed.',
        'stream_folder_refused' =>
          'Output is unavailable. The controller refused its stream folder.',
        _ => 'Output is unavailable.',
      },
      SupervisorNoticeKind.paneBusy => 'The pane is in copy mode.',
      SupervisorNoticeKind.writerBusy => 'Another writer is typing.',
      SupervisorNoticeKind.writerLost => 'Someone else took over typing.',
      SupervisorNoticeKind.inputLimited => 'Input is limited.',
      SupervisorNoticeKind.outputAvailable || SupervisorNoticeKind.mode => null,
    };
