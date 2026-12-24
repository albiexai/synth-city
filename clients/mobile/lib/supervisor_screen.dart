import 'dart:async';

import 'package:flutter/widgets.dart';

import 'factory_client.dart';
import 'terminal_screen.dart';

const _delays = [1, 2, 5, 10, 30]; // seconds

// A connection that stayed up this long starts the delays again.
const _stayedUp = Duration(seconds: 60);

void openSupervisorWatch(
  BuildContext context, {
  required FactoryClient client,
  required Uri origin,
  required int sessionId,
  required VoidCallback onSignInRequired,
}) {
  pushTerminal(
    context,
    TerminalScreen(
      memberName: 'Supervisor',
      connect: () =>
          keepWatching(() => client.watchSupervisor(origin, sessionId)),
      onSignInRequired: onSignInRequired,
    ),
  );
}

/// Watch, and connect again after a lost connection. Each connection is a new
/// watch with a new ticket. The stream closes after the last delay, so that the
/// screen offers Reconnect.
Stream<TerminalWatchEvent> keepWatching(
  Stream<SupervisorTerminalEvent> Function() open,
) {
  late final StreamController<TerminalWatchEvent> out;
  late final void Function() connect;
  StreamSubscription<SupervisorTerminalEvent>? feed;
  Timer? wait;
  Timer? steady;
  var failures = 0;

  void drop() {
    wait?.cancel();
    steady?.cancel();
    feed?.cancel().ignore();
    feed = null;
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

  connect = () {
    feed = open().listen(
      (event) {
        switch (event) {
          case SupervisorAttached():
            steady = Timer(_stayedUp, () => failures = 0);
            out.add(const TerminalConnected());
          case SupervisorOutput(:final text):
            out.add(TerminalOutput(text));
          case SupervisorNotice(kind: SupervisorNoticeKind.mode):
            break; // It only answers a request to type.
          case SupervisorNotice(:final kind, :final detail):
            out.add(TerminalNotice(_noticeText(kind, detail)));
          case SupervisorEnded(code: 4401):
            stop('Your access to this terminal ended.', refused: true);
          case SupervisorEnded(code: 4403):
            stop('The controller refused this connection.', refused: true);
          case SupervisorEnded(code: 4404):
            stop('The Supervisor terminal has ended.');
          case SupervisorEnded():
            retry();
        }
      },
      onError: (Object error) {
        switch (error) {
          case SignInRequired():
            drop();
            out.addError(error);
            unawaited(out.close());
          case ReadForbidden():
            stop('You can no longer watch this Supervisor.', refused: true);
          case SupervisorNeedsSignIn():
            stop(
              'Turn on sign-in on the controller. Then sign in on this phone.',
              refused: true,
            );
          default:
            retry();
        }
      },
      // Only the app ends a watch with no event: sign-out or a new factory.
      onDone: () => stop('The watch stopped.'),
    );
  };

  out = StreamController<TerminalWatchEvent>(
    onListen: () => connect(),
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
