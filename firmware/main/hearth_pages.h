#pragma once
// Night schedule for the Note4C, Vancouver local time. British Columbia
// stopped observing daylight saving time on 2026-11-01, so its civil time is
// permanently UTC-7 and the POSIX rule has no DST portion.
inline constexpr const char* kHearthTimeZone = "MST7";

// Daytime is 06:00-22:00. There is one screen, "home"; the rotation slots
// still change which page the device asks for on clock ticks, but every
// daytime slot asks for the same screen. Outside that window the device
// sleeps until 06:00.

inline const char* HearthSlotPage(int slot) {
    (void)slot;
    return "home";
}

inline int HearthRotationSlot(int minute) { return (minute / 10) % 3; }

constexpr int kHearthDayStartHour = 6;
constexpr int kHearthDayEndHour = 22;

inline bool HearthDaytime(int hour) { return hour >= kHearthDayStartHour && hour < kHearthDayEndHour; }

// Seconds from secs_since_midnight until the next occurrence of target_hour.
inline long long HearthSecondsUntilHour(int secs_since_midnight, int target_hour) {
    long long wait = target_hour * 3600LL - secs_since_midnight;
    return wait > 0 ? wait : wait + 86400;
}
