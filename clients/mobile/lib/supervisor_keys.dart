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

// The controller drops a character that Python calls "not printable": a control
// or format character, and every space but U+0020. It can also drop an emoji
// that is newer than its Unicode tables.
final _notWhole = RegExp(
  r'(?! )[\p{C}\p{Z}\u{1F6DC}\u{1FA70}-\u{1FAFF}]',
  unicode: true,
);

// The controller reads a lone Esc only when nothing follows it for 50 ms.
const _afterEscape = Duration(milliseconds: 150);

/// The controls under a Supervisor terminal. A control without a callback is
/// not shown.
class SupervisorControls extends StatefulWidget {
  const SupervisorControls({
    super.key,
    this.message,
    this.onType,
    this.onSignIn,
    this.onSend,
    this.onNote,
    this.onStop,
  });

  final String? message;
  final VoidCallback? onType;
  final VoidCallback? onSignIn;
  final bool Function(List<int> bytes)? onSend;

  /// Says why input went to the pane in another way than asked.
  final ValueChanged<String>? onNote;
  final VoidCallback? onStop;

  @override
  State<SupervisorControls> createState() => _SupervisorControlsState();
}

class _SupervisorControlsState extends State<SupervisorControls> {
  String? _editedPast; // The message that a new edit removed.

  // A low screen has no room for a message and the field: a new text removes
  // the message. Anything sent lets the next one show.
  void _edited() {
    if (MediaQuery.orientationOf(context) != Orientation.landscape) return;
    setState(() => _editedPast = widget.message);
  }

  bool _send(List<int> bytes) {
    setState(() => _editedPast = null);
    return widget.onSend!(bytes);
  }

  @override
  Widget build(BuildContext context) {
    final message = widget.message == _editedPast ? null : widget.message;
    final note = message == null
        ? null
        : Semantics(liveRegion: true, child: Text(message));
    // In landscape the message stands above the part that scrolls, so that it
    // is in sight where the controls are higher than their space. In portrait
    // it scrolls with them: it must not take the room of the field.
    final above =
        MediaQuery.orientationOf(context) == Orientation.landscape &&
        note != null;
    return LayoutBuilder(
      builder: (context, box) => Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (above)
            // One that is higher than the whole space scrolls by itself.
            ConstrainedBox(
              constraints: BoxConstraints(maxHeight: box.maxHeight),
              child: SingleChildScrollView(
                padding: const EdgeInsets.fromLTRB(16, 8, 16, 0),
                child: note,
              ),
            ),
          Flexible(
            child: SingleChildScrollView(
              reverse: true,
              padding: EdgeInsets.fromLTRB(16, above ? 0 : 8, 16, 8),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  if (!above && note != null) note,
                  if (widget.onType case final type?)
                    TextButton.icon(
                      onPressed: type,
                      icon: const Icon(Icons.keyboard_outlined),
                      label: const Text('Type'),
                    ),
                  if (widget.onSignIn case final signIn?)
                    TextButton.icon(
                      onPressed: () {
                        Navigator.of(context).pop();
                        signIn();
                      },
                      icon: const Icon(Icons.login),
                      label: const Text('Sign in again to control it'),
                    ),
                  if (widget.onSend != null)
                    _TypingBar(_send, widget.onNote, _edited),
                  if (widget.onStop case final stop?)
                    TextButton(
                      onPressed: stop,
                      child: const Text('Stop typing'),
                    ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}

/// The keys and the unsent text. The text lives only here: it goes with this
/// widget when typing ends.
class _TypingBar extends StatefulWidget {
  const _TypingBar(this.send, this.note, this.edited);
  final bool Function(List<int> bytes) send;
  final ValueChanged<String>? note;
  final VoidCallback edited; // The user changed the text.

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

  void _sendText({bool enter = false}) {
    final bytes = typedBytes(_text.text);
    if (_pause != null || bytes.isEmpty) return;
    final whole = !_notWhole.hasMatch(_text.text);
    // One frame: the controller takes or drops it as a whole, so Enter never
    // arrives without the text.
    final sent = widget.send([...bytes, if (enter && whole) 0x0d]);
    _text.clear();
    if (sent && enter && !whole) {
      widget.note?.call(
        'Typed without Enter. The controller can drop a character of this text.',
      );
    }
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
        LayoutBuilder(
          builder: (context, box) {
            // Nothing learns, corrects or restores what is typed here.
            final field = TextField(
              controller: _text,
              onChanged: (_) => widget.edited(),
              autocorrect: false,
              autofillHints: null, // No autofill service reads or fills it.
              enableSuggestions: false,
              enableIMEPersonalizedLearning: false,
              // The keyboard's own key never presses Enter in the pane.
              textInputAction: TextInputAction.done,
              // Unlike onSubmitted, this keeps the keyboard open.
              onEditingComplete: _sendText,
              // The buttons below come into view with the field.
              scrollPadding: const EdgeInsets.fromLTRB(20, 20, 20, 72),
              decoration: const InputDecoration(
                labelText: 'Text to send',
                border: OutlineInputBorder(),
              ),
            );
            final actions = [
              OutlinedButton(
                onPressed: ready ? _sendText : null,
                child: const Text('Type'),
              ),
              FilledButton(
                onPressed: ready ? () => _sendText(enter: true) : null,
                child: const Text('Type and press Enter'),
              ),
            ];
            // A wide screen is a low one: the buttons stand beside the field.
            if (box.maxWidth >= 600) {
              return Row(
                spacing: 8,
                children: [
                  Expanded(child: field),
                  ...actions,
                ],
              );
            }
            return Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                field,
                Wrap(
                  alignment: WrapAlignment.end,
                  spacing: 8,
                  children: actions,
                ),
              ],
            );
          },
        ),
      ],
    );
  }
}
