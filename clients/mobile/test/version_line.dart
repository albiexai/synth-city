import 'package:synth_mobile/app_version.g.dart';

final _app = appVersion.split('.').take(2).map(int.parse).toList();
final _major = _app[0], _minor = _app[1];

/// Controller versions beside the app's own version. A release changes `appVersion`,
/// so a test that names these versions itself fails at the next minor release.
final supportedVersion = '$_major.${_minor == 0 ? 0 : _minor - 1}.0';
final tooOldVersion = _minor < 2 ? '${_major - 1}.0.0' : '$_major.${_minor - 2}.0';
final tooNewVersion = '$_major.${_minor + 1}.0';
