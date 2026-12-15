import 'app_version.g.dart';

typedef VersionNotice = ({String title, String message});

/// Validate version labels from public health or a signed-in identity.
final class ControllerVersion {
  const ControllerVersion._(this.label, this.notice);

  static const unknown = ControllerVersion._('Unknown', null);
  final String label;
  final VersionNotice? notice;

  static final _release = RegExp(
    r'^v?(0|[1-9]\d*)\.(0|[1-9]\d*)(?:\.(?:0|[1-9]\d*))?'
    r'(?:-[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?'
    r'(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?$',
  );

  static (int, int)? _line(String value) {
    final match = _release.firstMatch(value);
    if (match == null) return null;
    final major = int.tryParse(match[1]!);
    final minor = int.tryParse(match[2]!);
    if (major == null || minor == null) return null;
    return (major, minor);
  }

  static ControllerVersion read(Object? value, {String app = appVersion}) {
    if (value is! String || value.length > 64) return unknown;
    if (value == 'dev') return const ControllerVersion._('dev', null);
    final factory = _line(value);
    if (factory == null) return unknown;
    final client = _line(app);
    if (client == null) return ControllerVersion._(value, null);

    final (major, minor) = client;
    final (otherMajor, otherMinor) = factory;
    final oldest = minor == 0 ? 0 : minor - 1;
    final tooOld =
        otherMajor < major || (otherMajor == major && otherMinor < oldest);
    final tooNew =
        otherMajor > major || (otherMajor == major && otherMinor > minor);
    if (!tooOld && !tooNew) return ControllerVersion._(value, null);

    final range = minor == 0 ? '$major.0' : '$major.$oldest or $major.$minor';
    final update = tooOld ? 'Update the controller.' : 'Update the app.';
    return ControllerVersion._(value, (
      title: tooOld ? 'Controller too old' : 'Controller too new',
      message: 'This factory runs $value. This app supports $range. $update',
    ));
  }
}
