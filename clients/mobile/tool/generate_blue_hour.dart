import 'dart:io';
import 'dart:math' as math;

// Only ship roles consumed by the app. CSS chart, gradient and layout tokens
// are intentionally outside the mobile contract.
const _tokens = [
  'background',
  'foreground',
  'card',
  'popover',
  'primary',
  'primary-foreground',
  'secondary',
  'secondary-foreground',
  'muted',
  'muted-foreground',
  'accent',
  'accent-foreground',
  'success',
  'success-foreground',
  'warning',
  'warning-foreground',
  'destructive',
  'destructive-foreground',
  'info',
  'info-foreground',
  'border',
  'ring',
];

// CSS Color 4 HSL -> sRGB, rounded once at the 8-bit storage boundary.
int _argb(String value) {
  final hsl = RegExp(r'^(-?[\d.]+)\s+([\d.]+)%\s+([\d.]+)%$').firstMatch(value);
  if (hsl == null) throw FormatException('Expected an HSL triplet: $value');
  final hue = double.parse(hsl[1]!) / 30;
  final saturation = double.parse(hsl[2]!) / 100;
  final lightness = double.parse(hsl[3]!) / 100;
  final chroma = saturation * math.min(lightness, 1 - lightness);
  int channel(int n) {
    final k = (n + hue) % 12;
    final ramp = math.min(k - 3, 9 - k).clamp(-1, 1);
    return ((lightness - chroma * ramp) * 255).round();
  }

  return 0xff000000 | channel(0) << 16 | channel(8) << 8 | channel(4);
}

Map<String, int> cssColors(String css, String selector) {
  final rules = RegExp(
    '(?:^|[{};])\\s*${RegExp.escape(selector)}\\s*\\{([^{}]*)\\}',
  );
  final declarations = RegExp(r'--([\w-]+)\s*:\s*([^;]+)(?:;|$)');
  final values = <String, String>{};
  final source = css.replaceAll(RegExp(r'/\*[\s\S]*?\*/'), '');
  for (final rule in rules.allMatches(source)) {
    for (final entry in declarations.allMatches(rule[1]!)) {
      values[entry[1]!] = entry[2]!.trim();
    }
  }
  return {
    for (final token in _tokens)
      token: _argb(
        values[token] ?? (throw FormatException('Missing $selector --$token')),
      ),
  };
}

void main() {
  final css = File.fromUri(
    Platform.script.resolve('../../../frontend/src/index.css'),
  ).readAsStringSync();
  final output = StringBuffer()
    ..writeln('// Generated from frontend/src/index.css. Do not edit by hand.')
    ..writeln(
      '// Regenerate from clients/mobile: dart tool/generate_blue_hour.dart',
    )
    ..writeln("part of 'blue_hour.dart';");
  for (final (name, selector) in [('light', ':root'), ('dark', '.dark')]) {
    final colors = cssColors(css, selector);
    final qualifier = name == 'dark' ? 'values-night' : 'values';
    final rgb = colors['background']!.toRadixString(16).substring(2);
    File.fromUri(
      Platform.script.resolve(
        '../android/app/src/main/res/$qualifier/blue_hour.xml',
      ),
    ).writeAsStringSync(
      '<!-- Generated from frontend/src/index.css. -->\n'
      '<resources>\n    <color name="launch_background">#$rgb</color>\n</resources>\n',
    );
    output.writeln('\nconst _$name = (');
    for (final entry in colors.entries) {
      final field = entry.key.replaceAllMapped(
        RegExp('-([a-z])'),
        (m) => m[1]!.toUpperCase(),
      );
      output.writeln('  $field: Color(0x${entry.value.toRadixString(16)}),');
    }
    output.writeln(');');
  }
  File.fromUri(
    Platform.script.resolve('../lib/blue_hour_tokens.g.dart'),
  ).writeAsStringSync(output.toString());
}
