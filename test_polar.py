import time
from pathlib import Path
from datetime import datetime
from polar import PolarPy


RECORDING_DURATION = 60

# Create the Polar monitor object
polar = PolarPy()

# Create a unique test output file
output_dir = Path("HR_test_data")
output_dir.mkdir(exist_ok=True)

filename = datetime.now().strftime(
    "polar_test_%Y%m%d_%H%M%S.csv"
)
output_file = output_dir / filename

try:
    print("Connecting to Polar H10...")

    polar.connect_threaded()

    if not polar.wait_until_connected(timeout=20):
        raise RuntimeError("Could not connect to Polar H10.")

    print("Polar connected successfully!")

    # Establish a shared recording clock
    start_time = time.perf_counter()

    # Start CSV logger
    polar.start_csv_logger(str(output_file))

    # Start continuous HR and R-R recording
    polar.start_stream_threaded(
        print_samples=True,
        log_to_csv=True,
        shared_ts_provider=lambda: (
            time.perf_counter() - start_time
        )
    )

    print(f"Recording for {RECORDING_DURATION} seconds...")

    time.sleep(RECORDING_DURATION)

except KeyboardInterrupt:
    print("\nRecording stopped manually.")

finally:
    polar.stop_stream_threaded(disconnect=True)
    polar.disconnect_threaded()
    polar.stop_csv_logger()

    print("Recording finished.")
    print(f"Output file: {output_file}")
