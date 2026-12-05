import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

part 'blue_hour_tokens.g.dart';

@immutable
class BlueHourRoles extends ThemeExtension<BlueHourRoles> {
  const BlueHourRoles._({
    required this.success,
    required this.onSuccess,
    required this.warning,
    required this.onWarning,
    required this.accent,
    required this.onAccent,
  });

  final Color success, onSuccess, warning, onWarning, accent, onAccent;

  static BlueHourRoles of(BuildContext context) {
    final theme = Theme.of(context);
    return theme.extension<BlueHourRoles>() ??
        blueHourTheme(theme.brightness).extension<BlueHourRoles>()!;
  }

  ({Color fill, Color ink})? workCategory(String category) =>
      switch (category) {
        'active' || 'finished' => (fill: success, ink: onSuccess),
        'attention' || 'review' => (fill: warning, ink: onWarning),
        _ => null,
      };

  @override
  BlueHourRoles copyWith({
    Color? success,
    Color? onSuccess,
    Color? warning,
    Color? onWarning,
    Color? accent,
    Color? onAccent,
  }) => BlueHourRoles._(
    success: success ?? this.success,
    onSuccess: onSuccess ?? this.onSuccess,
    warning: warning ?? this.warning,
    onWarning: onWarning ?? this.onWarning,
    accent: accent ?? this.accent,
    onAccent: onAccent ?? this.onAccent,
  );

  @override
  BlueHourRoles lerp(BlueHourRoles? other, double t) {
    if (other == null) return this;
    return BlueHourRoles._(
      success: Color.lerp(success, other.success, t)!,
      onSuccess: Color.lerp(onSuccess, other.onSuccess, t)!,
      warning: Color.lerp(warning, other.warning, t)!,
      onWarning: Color.lerp(onWarning, other.onWarning, t)!,
      accent: Color.lerp(accent, other.accent, t)!,
      onAccent: Color.lerp(onAccent, other.onAccent, t)!,
    );
  }
}

final _lightTheme = _buildTheme(Brightness.light);
final _darkTheme = _buildTheme(Brightness.dark);

ThemeData blueHourTheme(Brightness brightness) =>
    brightness == Brightness.dark ? _darkTheme : _lightTheme;

ThemeData _buildTheme(Brightness brightness) {
  final dark = brightness == Brightness.dark;
  final p = dark ? _dark : _light;
  final scheme = ColorScheme(
    brightness: brightness,
    primary: p.primary,
    onPrimary: p.primaryForeground,
    primaryContainer: p.primary,
    onPrimaryContainer: p.primaryForeground,
    secondary: p.info,
    onSecondary: p.infoForeground,
    secondaryContainer: p.secondary,
    onSecondaryContainer: p.secondaryForeground,
    tertiary: p.success,
    onTertiary: p.successForeground,
    tertiaryContainer: p.accent,
    onTertiaryContainer: p.accentForeground,
    error: p.destructive,
    onError: p.destructiveForeground,
    surface: p.background,
    onSurface: p.foreground,
    surfaceContainerLowest: p.background,
    surfaceContainerLow: p.card,
    surfaceContainer: p.card,
    surfaceContainerHigh: p.popover,
    surfaceContainerHighest: p.muted,
    onSurfaceVariant: p.mutedForeground,
    // Decorative hairlines can be subtle. Control boundaries need contrast.
    outline: p.mutedForeground,
    outlineVariant: p.border,
    inverseSurface: p.foreground,
    onInverseSurface: p.background,
    inversePrimary: dark ? _light.primary : _dark.primary,
    surfaceTint: Colors.transparent,
  );
  final iconBrightness = dark ? Brightness.light : Brightness.dark;
  final chromeStyle = ButtonStyle(
    foregroundColor: WidgetStateProperty.resolveWith(
      (states) => states.contains(WidgetState.disabled)
          ? p.mutedForeground
          : p.foreground,
    ),
  );
  return ThemeData(
    useMaterial3: true,
    colorScheme: scheme,
    // Override the used roles, not the platform typeface. Material supplies
    // the native font and fallback glyphs for each locale.
    textTheme: TextTheme(
      headlineMedium: const TextStyle(
        fontSize: 28,
        height: 1.15,
        fontWeight: FontWeight.w600,
        fontFeatures: [FontFeature.tabularFigures()],
      ),
      titleLarge: const TextStyle(
        fontSize: 22,
        height: 1.25,
        fontWeight: FontWeight.w600,
      ),
      titleMedium: const TextStyle(
        fontSize: 16,
        height: 1.25,
        fontWeight: FontWeight.w600,
      ),
      bodyMedium: const TextStyle(fontSize: 14, height: 1.4),
      bodySmall: TextStyle(fontSize: 12, height: 1.4, color: p.mutedForeground),
      labelLarge: const TextStyle(
        fontSize: 14,
        height: 1.25,
        fontWeight: FontWeight.w600,
        fontFeatures: [FontFeature.tabularFigures()],
      ),
      labelMedium: TextStyle(
        fontSize: 12,
        height: 1.3,
        fontWeight: FontWeight.w600,
        letterSpacing: 0.4,
        color: p.mutedForeground,
      ),
    ),
    extensions: [
      BlueHourRoles._(
        success: p.success,
        onSuccess: p.successForeground,
        warning: p.warning,
        onWarning: p.warningForeground,
        accent: p.accent,
        onAccent: p.accentForeground,
      ),
    ],
    appBarTheme: AppBarThemeData(
      backgroundColor: p.background,
      scrolledUnderElevation: 0,
      systemOverlayStyle: SystemUiOverlayStyle(
        statusBarColor: p.background,
        statusBarBrightness: brightness,
        statusBarIconBrightness: iconBrightness,
        systemNavigationBarColor: p.background,
        systemNavigationBarIconBrightness: iconBrightness,
      ),
    ),
    listTileTheme: ListTileThemeData(
      iconColor: p.mutedForeground,
      selectedTileColor: p.accent,
      selectedColor: p.accentForeground,
    ),
    navigationBarTheme: NavigationBarThemeData(
      indicatorColor: p.accent,
      iconTheme: WidgetStateProperty.resolveWith(
        (states) => IconThemeData(
          color: states.contains(WidgetState.selected)
              ? p.accentForeground
              : p.mutedForeground,
        ),
      ),
    ),
    iconButtonTheme: IconButtonThemeData(style: chromeStyle),
    outlinedButtonTheme: OutlinedButtonThemeData(style: chromeStyle),
    textButtonTheme: TextButtonThemeData(style: chromeStyle),
    filledButtonTheme: FilledButtonThemeData(
      style: FilledButton.styleFrom(
        disabledForegroundColor: p.mutedForeground,
        disabledBackgroundColor: p.muted,
      ),
    ),
    inputDecorationTheme: InputDecorationThemeData(
      focusedBorder: UnderlineInputBorder(
        borderSide: BorderSide(color: p.ring, width: 2),
      ),
    ),
    textSelectionTheme: TextSelectionThemeData(
      cursorColor: p.primary,
      selectionColor: p.accent,
      selectionHandleColor: p.primary,
    ),
  );
}
