import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';

/// The keys of the key bar, with the bytes that the controller reads for them.
enum SupervisorKey {
  escape('Esc', [0x1b]),
  tab('Tab', [0x09]),
  up('Up', [0x1b, 0x5b, 0x41]),
  down('Down', [0x1b, 0x5b, 0x42]),
  right('Right', [0x1b, 0x5b, 0x43]),
  left('Left', [0x1b, 0x5b, 0x44]),
  enter('Enter', [0x0d]),
  interrupt('Ctrl-C', [0x03]);

  const SupervisorKey(this.label, this.bytes);
  final String label;
  final List<int> bytes;
}

final _controls = RegExp(r'[\x00-\x1f\x7f-\x9f]');

/// Typed or pasted text as input. The controller reads a control character as a
/// key, so none passes: only the key bar presses keys.
List<int> typedBytes(String text) =>
    utf8.encode(text.replaceAll(_controls, ''));

// The controller reads a lone Esc only when nothing follows it for 50 ms.
const _afterEscape = Duration(milliseconds: 150);

/// The controls under a Supervisor terminal. A control without a callback is
/// not shown.
class SupervisorControls extends StatelessWidget {
  const SupervisorControls({
    super.key,
    this.message,
    this.onType,
    this.onSignIn,
    this.onSend,
    this.onStop,
  });

  final String? message;
  final VoidCallback? onType;
  final VoidCallback? onSignIn;
  final bool Function(List<int> bytes)? onSend;
  final VoidCallback? onStop;

  @override
  Widget build(BuildContext context) {
    // Leave room for the terminal, also with the phone's keyboard open.
    final room =
        MediaQuery.sizeOf(context).height -
        MediaQuery.viewInsetsOf(context).bottom;
    return ConstrainedBox(
      constraints: BoxConstraints(maxHeight: room * 0.5),
      child: SingleChildScrollView(
        reverse: true,
        padding: const EdgeInsets.fromLTRB(16, 8, 16, 8),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            if (message case final message?)
              Semantics(liveRegion: true, child: Text(message)),
            if (onType case final type?)
              TextButton.icon(
                onPressed: type,
                icon: const Icon(Icons.keyboard_outlined),
                label: const Text('Type'),
              ),
            if (onSignIn case final signIn?)
              TextButton.icon(
                onPressed: () {
                  Navigator.of(context).pop();
                  signIn();
                },
                icon: const Icon(Icons.login),
                label: const Text('Sign in again to control it'),
              ),
            if (onSend case final send?) _TypingBar(send),
            if (onStop case final stop?)
              TextButton(onPressed: stop, child: const Text('Stop typing')),
          ],
        ),
      ),
    );
  }
}

/// The keys and the unsent text. The text lives only here: it goes with this
/// widget when typing ends.
class _TypingBar extends StatefulWidget {
  const _TypingBar(this.send);
  final bool Function(List<int> bytes) send;

  @override
  State<_TypingBar> createState() => _TypingBarState();
}

class _TypingBarState extends State<_TypingBar> {
  final _text = TextEditingController();
  Timer? _pause; // Runs after Esc.

  void _press(SupervisorKey key) {
    if (!widget.send(key.bytes) || key != SupervisorKey.escape) return;
    setState(() {
      _pause = Timer(_afterEscape, () => setState(() => _pause = null));
    });
  }

  void _sendText() {
    final bytes = typedBytes(_text.text);
    if (_pause != null || bytes.isEmpty) return;
    widget.send(bytes);
    _text.clear();
  }

  @override
  void dispose() {
    _pause?.cancel();
    _text.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final ready = _pause == null;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Wrap(
          spacing: 8,
          children: [
            for (final key in SupervisorKey.values)
              OutlinedButton(
                onPressed: ready ? () => _press(key) : null,
                child: Text(key.label),
              ),
          ],
        ),
        const SizedBox(height: 8),
        // Nothing learns, corrects or restores what is typed here.
        TextField(
          controller: _text,
          autocorrect: false,
          enableSuggestions: false,
          enableIMEPersonalizedLearning: false,
          textInputAction: TextInputAction.send,
          // Unlike onSubmitted, this keeps the keyboard open.
          onEditingComplete: _sendText,
          decoration: InputDecoration(
            labelText: 'Text to send',
            border: const OutlineInputBorder(),
            suffixIcon: IconButton(
              tooltip: 'Send text',
              onPressed: ready ? _sendText : null,
              icon: const Icon(Icons.send),
            ),
          ),
        ),
      ],
    );
  }
}
