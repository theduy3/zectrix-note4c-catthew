#include <cassert>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <initializer_list>
#include "../firmware/main/hearth_pages.h"

extern "C" int setenv(const char*, const char*, int);
extern "C" void tzset(void);

int main() {
    // One screen: every rotation slot asks for the home page.
    for (int minute = 0; minute < 60; ++minute) {
        assert(!std::strcmp(HearthSlotPage(HearthRotationSlot(minute)), "home"));
    }

    // Daytime window is [06:00, 22:00).
    assert(!HearthDaytime(5));
    assert(HearthDaytime(6));
    assert(HearthDaytime(7));
    assert(HearthDaytime(15));
    assert(HearthDaytime(21));
    assert(!HearthDaytime(22));
    assert(!HearthDaytime(0));
    assert(!HearthDaytime(3));

    // Wake timer always targets the next 06:00 local.
    assert(HearthSecondsUntilHour(22 * 3600, kHearthDayStartHour) == 8 * 3600);          // 22:00 -> 06:00
    assert(HearthSecondsUntilHour(23 * 3600 + 59 * 60 + 59, kHearthDayStartHour) == 6 * 3600 + 1);
    assert(HearthSecondsUntilHour(0, kHearthDayStartHour) == 6 * 3600);                  // midnight -> 06:00
    assert(HearthSecondsUntilHour(5 * 3600 + 30 * 60, kHearthDayStartHour) == 30 * 60);  // 05:30 -> 06:00
    assert(HearthSecondsUntilHour(6 * 3600, kHearthDayStartHour) == 24 * 3600);          // exactly 06:00 -> next day
    assert(HearthSecondsUntilHour(10 * 3600, kHearthDayStartHour) == 20 * 3600);         // 10:00 -> next 06:00

    // Vancouver is fixed UTC-7 after daylight saving ended. At noon UTC the
    // firmware's clock is 05:00 in both winter and what used to be DST season.
    assert(setenv("TZ", kHearthTimeZone, 1) == 0);
    tzset();
    for (time_t epoch : {time_t(1800014400), time_t(1778846400), time_t(1796126400)}) {
        tm local{};
        assert(localtime_r(&epoch, &local) == &local);
        assert(local.tm_hour == 5);
        assert(local.tm_min == 0);
        assert(local.tm_isdst == 0);
    }

    std::puts("NOTE4C_PAGES_OK");
    return 0;
}
