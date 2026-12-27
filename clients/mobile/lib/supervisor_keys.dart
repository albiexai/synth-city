import 'dart:convert';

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
