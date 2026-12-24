import 'dart:async';

import 'package:flutter/widgets.dart';

import 'factory_client.dart';
import 'terminal_screen.dart';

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
      connect: () => supervisorFeed(client.watchSupervisor(origin, sessionId)),
      onSignInRequired: onSignInRequired,
    ),
  );
}

/// One Supervisor watch, as the terminal screen reads it. A lost connection
/// ends the stream, so that the screen offers Reconnect. That opens a new watch.
Stream<TerminalWatchEvent> supervisorFeed(
  Stream<SupervisorTerminalEvent> source,
) {
  late final StreamController<TerminalWatchEvent> out;
  StreamSubscription<SupervisorTerminalEvent>? feed;

  void end() {
    feed?.cancel().ignore();
    unawaited(out.close());
  }

  void stop(String message, {bool refused = false}) {
    out.add(TerminalStopped(message, refused: refused));
    end();
  }

  void listen() {
    feed = source.listen(
      (event) {
        switch (event) {
          case SupervisorAttached():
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
            end();
        }
      },
      onError: (Object error) {
        switch (error) {
          case ReadForbidden():
            stop('You can no longer watch this Supervisor.', refused: true);
          case SupervisorNeedsSignIn():
            stop(
              'Turn on sign-in on the controller. Then sign in on this phone.',
              refused: true,
            );
          default:
            out.addError(error);
            end();
        }
      },
      // Only the app ends a watch with no event: sign-out or a new factory.
      onDone: () => stop('The watch stopped.'),
    );
  }

  out = StreamController<TerminalWatchEvent>(
    onListen: listen,
    onCancel: () => feed?.cancel().ignore(),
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
