import android.app.ActivityManager;
import android.content.Context;
import android.os.Build;
import android.os.Handler;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;

/** Prints a single advertised RAM result and exits, without starting an Activity. */
public final class PerfCollectAdvertisedRam {
    private static long androidAdvertisedRam() {
        if (Build.VERSION.SDK_INT < 34) {
            return 0;
        }
        try {
            // app_process has no application Context. getMemoryInfo only calls the system service.
            Constructor<ActivityManager> constructor =
                    ActivityManager.class.getDeclaredConstructor(Context.class, Handler.class);
            constructor.setAccessible(true);
            ActivityManager manager = constructor.newInstance(null, null);
            ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
            manager.getMemoryInfo(info);
            return info.advertisedMem;
        } catch (ReflectiveOperationException | RuntimeException | LinkageError unavailable) {
            return 0;
        }
    }

    private static long xiaomiAdvertisedRam() {
        try {
            // Verified on HyperOS 1.0.7 (Android 13), using the capacity method from its framework.
            Class<?> hardwareInfo = Class.forName("miui.util.HardwareInfo");
            Method method = hardwareInfo.getMethod("getTotalPhysicalMemory");
            if (method.getReturnType() != long.class || !Modifier.isStatic(method.getModifiers())) {
                return 0;
            }
            return (Long) method.invoke(null);
        } catch (ReflectiveOperationException | RuntimeException | LinkageError unavailable) {
            return 0;
        }
    }

    private static boolean supportedCapacity(long value) {
        return value >= 1_000_000_000L && value <= (256L << 30);
    }

    public static void main(String[] args) {
        long value = androidAdvertisedRam();
        String source = "system";
        if (!supportedCapacity(value)) {
            value = xiaomiAdvertisedRam();
            source = "miui";
        }
        if (supportedCapacity(value)) {
            System.out.println("PERFCOLLECT_RAM_V1 " + source + " " + value);
        }
    }
}
