import time
from gpiozero import LED, Button
from socket import *
from netifaces import interfaces, ifaddresses, AF_INET
from threading import Thread, Lock, Event
import os
from datetime import datetime
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation

from luma.led_matrix.device import max7219
from luma.core.interface.serial import spi, noop
from PIL import Image, ImageDraw
from collections import deque
import pandas as pd
import paho.mqtt.client as mqtt
import json


VERSIONNUMBER = 7
# packet type definitions
LIGHT_UPDATE_PACKET = 0
RESET_SWARM_PACKET = 1
CHANGE_TEST_PACKET = 2   # Not Implemented
RESET_ME_PACKET = 3
DEFINE_SERVER_LOGGER_PACKET = 4
LOG_TO_SERVER_PACKET = 5
MASTER_CHANGE_PACKET = 6
BLINK_BRIGHT_LED = 7

MYPORT = 2910

SWARMSIZE = 3

logString = ""

# Define flashing intervals
MAX_INTERVAL = 1.0  # Slowest flash rate in seconds
MIN_INTERVAL = 0.001  # Fastest flash rate in seconds


# To track current Master, flash interval, cumulative master durations
current_master_id = None
master_led_pin = None
flash_interval = MAX_INTERVAL
lock = Lock()
cumulative_durations = {}  # Dictionary to store cumulative durations
last_master_timestamp = None  # Timestamp of the last received data for the Master


reset_event = Event() # Event to indicate button has been pressed to reset pi and ESPs

# Assign GPIO pins for each RGB LED
RGB_PINS = {"red": LED(16), "green": LED(20), "blue": LED(21)}
esp_color_map = {}
colors = ["red", "green", "blue"]

yellow_led = LED(12) # Assign GPIO 12 to yellow LED
button = Button(5) # Assign GPIO 5 to button (using internal pull up)

# Directory for storing logs
LOG_DIR = "logs"
log_filename = None

# Get the directory of the current file
current_directory = os.path.dirname(os.path.abspath(__file__))

# Initialize MQTT client
client = mqtt.Client()
client.connect("localhost", 1883) # Setting up MQTT broker

# Variables for graph
graph_data = []  # For photocell trace
time_window = 30  # 30 seconds window for graph
bucket_lock = Lock()


# Ensure the log directory exists
if not os.path.exists(LOG_DIR):
    os.makedirs(LOG_DIR)
    print(f"Log directory created: {LOG_DIR}")

# Function to create a new log file in the logs directory
def create_new_log_file():
    global log_filename
    current_time = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    log_filename = os.path.join(LOG_DIR, f"log_{current_time}.csv")
    # Initialize the CSV file with headers
    with open(log_filename, "w") as log_file:
        log_file.write("Timestamp,Master,Reading\n")  # CSV headers
    print(f"New CSV log file created: {log_filename}")

# Function to save data to the log file
def save_data_to_file(data):
    global log_filename
    if not log_filename:
        create_new_log_file()

    with open(log_filename, "a") as log_file:
        log_file.write(f"{data}\n")
    print(f"Data logged: {data}")

# Send saved logfile to node red
def send_logfile_to_node_red():
    path_to_log_file = f"{current_directory}/{log_filename}"
    client.publish("node-red/logfile", json.dumps(path_to_log_file))


# Display in 8x8 LED matrix

# Initialize Dot Matrix Module
serial = spi(port=0, device=0, gpio=noop())
device = max7219(serial, cascaded=1, block_orientation=90)
device.contrast(16)  # Adjust brightness (range 0-255)

# Constants
DISPLAY_REFRESH_INTERVAL = 1  # Refresh display every second
SENSOR_MAX = 1023  # Maximum value from the sensor
MATRIX_HEIGHT = 8  # LED Matrix height in pixels
MATRIX_WIDTH = 8  # LED Matrix width in pixels
TIME_WINDOW = 30  # Total time window in seconds
BUCKET_DURATION = TIME_WINDOW / MATRIX_WIDTH  # Each bucket lasts ~ 4 seconds
current_bucket_index = 0  # Start with bucket 0

# Data storage
buckets = deque([{"values": [], "average": None} for _ in range(MATRIX_WIDTH)], maxlen=MATRIX_WIDTH)
last_bucket_start_time = time.time()

# Function to scale sensor value to fit matrix height
def scale_value(value, max_value, height):
    """Scale a sensor value to fit the LED matrix height."""
    return max(0, min(height, int((value / max_value) * height)))

# Function to display data on the led matrix
def display_led_matrix():
    global buckets
    """Continuously update the LED matrix display."""
    while True:
        # Create an image for the matrix
        image = Image.new("1", (MATRIX_WIDTH, MATRIX_HEIGHT))
        draw = ImageDraw.Draw(image)

        # Draw each bucket as a column
        with bucket_lock:
            for i, bucket in enumerate(buckets):
                if bucket["average"] is not None and bucket["average"] > 0:
                    bar_height = scale_value(bucket["average"], SENSOR_MAX, MATRIX_HEIGHT)
                    draw.rectangle((i, MATRIX_HEIGHT - bar_height, i, MATRIX_HEIGHT - 1), fill=1)

        # Update the matrix
        device.display(image)

        # Wait before refreshing again
        time.sleep(DISPLAY_REFRESH_INTERVAL)

# Function to handle new sensor data
def add_to_bucket(sensor_value):
    global buckets, current_bucket_index, last_bucket_start_time

    current_time = time.time()
    elapsed_time = current_time - last_bucket_start_time

    with bucket_lock:
        if elapsed_time < BUCKET_DURATION:
            # Add to the current bucket if within the same time window
            bucket = buckets[current_bucket_index]
            bucket["values"].append(sensor_value)
            bucket["average"] = sum(bucket["values"]) / len(bucket["values"])
            print(f"Updated Bucket {current_bucket_index}: {bucket}")
        else:
            # Start a new bucket if the time window has elapsed
            if current_bucket_index < MATRIX_WIDTH - 1:
                current_bucket_index += 1  # Move to the next bucket
                buckets[current_bucket_index] = {"values": [sensor_value], "average": sensor_value}
                print(f"Started new Bucket {current_bucket_index}: {buckets[current_bucket_index]}")
            else:
                # Rolling behavior: shift buckets left and add new data to the last bucket
                for i in range(MATRIX_WIDTH - 1):
                    buckets[i] = buckets[i + 1]  # Shift left
                buckets[-1] = {"values": [sensor_value], "average": sensor_value}
                print(f"Rolling Buckets: Added to Bucket 7, shifted others left")

            # Reset the bucket start time
            last_bucket_start_time = current_time


def SendDEFINE_SERVER_LOGGER_PACKET(s):
    print("DEFINE_SERVER_LOGGER_PACKET Sent") 
    s.setsockopt(SOL_SOCKET, SO_BROADCAST, 1)

	# get IP address
    for ifaceName in interfaces():
        if ifaceName in ('wlan0', 'wlan1'):  # check for wlan0 or wlan1
            addresses = ifaddresses(ifaceName).get(AF_INET, [{'addr': 'No IP addr'}])
            myIP = addresses[0]['addr'].split('.') if addresses else 'No IP addr'
            break  # Exit the loop once wlan0 or wlan1 is found
  
    if myIP == 'No IP addr':
        print("wireless interface not found or has no IP address")

    data= ["" for i in range(9)]

    
    data[0] = int("F0", 16).to_bytes(1,'little') 
    data[1] = int(DEFINE_SERVER_LOGGER_PACKET).to_bytes(1,'little')
    data[2] = int("FF", 16).to_bytes(1,'little') # swarm id (FF means not part of swarm)
    data[3] = int(VERSIONNUMBER).to_bytes(1,'little')
    data[4] = int(myIP[0]).to_bytes(1,'little') # 1 octet of ip
    data[5] = int(myIP[1]).to_bytes(1,'little') # 2 octet of ip
    data[6] = int(myIP[2]).to_bytes(1,'little') # 3 octet of ip
    data[7] = int(myIP[3]).to_bytes(1,'little') # 4 octet of ip
    data[8] = int(0x0F).to_bytes(1,'little')
    mymessage = ''.encode()  	
    s.sendto(mymessage.join(data), ('<broadcast>'.encode(), MYPORT))

# set up sockets for UDP

s=socket(AF_INET, SOCK_DGRAM)
host = 'localhost';
s.bind(('',MYPORT))

print("--------------")
print("LightSwarm Logger")
print("--------------")

 
# first send out DEFINE_SERVER_LOGGER_PACKET to tell swarm where to send logging information 
SendDEFINE_SERVER_LOGGER_PACKET(s)
time.sleep(3)
SendDEFINE_SERVER_LOGGER_PACKET(s)
# Server IP broadcast interval set to 200 ms
server_broadcast_interval = 0.2
last_server_broadcast = time.time()


# swarmStatus
swarmStatus = [[0 for x  in range(6)] for x in range(SWARMSIZE)]

# 6 items per swarm item

# 0 - NP  Not present, P = present, TO = time out
# 1 - timestamp of last LIGHT_UPDATE_PACKET received
# 2 - Master or slave status   M S
# 3 - Current Test Item - 0 - sensorValue
# 4 - Current Test Direction  0 >=   1 <=
# 5 - IP Address of Swarm


for i in range(0,SWARMSIZE):
	swarmStatus[i][0] = "NP"
	swarmStatus[i][5] = 0

def reset_system():
    global current_master_id, master_led_pin, flash_interval, last_server_broadcast, cumulative_durations
    global graph_data, log_filename
    # reset system
    reset_event.set()
    append_masters_and_durations_to_log()
    send_logfile_to_node_red(log_filename)

    current_master_id = None
    master_led_pin = None
    flash_interval = MAX_INTERVAL
    cumulative_durations.clear()
    graph_data.clear()

    # Send reset swarm packet
    SendRESET_SWARM_PACKET(s)

    # Start a new log file
    create_new_log_file()

    # turn yellow LED on for 3 seconds
    yellow_led.on()
    time.sleep(3) 
    yellow_led.off()

    # start fresh session
    reset_event.clear()

    # Send Server IP Packet so ESPs can discover pi
    SendDEFINE_SERVER_LOGGER_PACKET(s)
    SendDEFINE_SERVER_LOGGER_PACKET(s)
    last_server_broadcast = time.time()

def SendRESET_SWARM_PACKET(s):
    print("RESET_SWARM_PACKET Sent") 
    s.setsockopt(SOL_SOCKET, SO_BROADCAST, 1)

    data= ["" for i in range(9)]

    data[0] = int("F0", 16).to_bytes(1,'little')
    
    data[1] = int(RESET_SWARM_PACKET).to_bytes(1,'little')
    data[2] = int("FF", 16).to_bytes(1,'little') # swarm id (FF means not part of swarm)
    data[3] = int(VERSIONNUMBER).to_bytes(1,'little')
    data[4] = int(0x00).to_bytes(1,'little')
    data[5] = int(0x00).to_bytes(1,'little')
    data[6] = int(0x00).to_bytes(1,'little')
    data[7] = int(0x00).to_bytes(1,'little')
    data[8] = int(0x0F).to_bytes(1,'little')
      	
    mymessage = ''.encode()  	
    s.sendto(mymessage.join(data), ('<broadcast>'.encode(), MYPORT))

# Function to get or assign color for an ESP ID
def get_esp_color(esp_id):
    if esp_id not in esp_color_map:
        # Assign the next color if there are colors left
        if colors:
            new_color = colors.pop(0)
            esp_color_map[esp_id] = new_color
            print(f"ESP ID {esp_id} is assigned to color {new_color}")
        else:
            print("No colors available for new ESP ID.")
    return RGB_PINS[esp_color_map.get(esp_id)]


# Function to control LED flashing based on the current master
def flash_master_led():
    global master_led_pin, flash_interval
    while True:
        if not reset_event.is_set():
            with lock:
                led_pin = master_led_pin
                interval = flash_interval
            
            if led_pin is not None:
                led_pin.on()
                time.sleep(interval)
                led_pin.off()
                time.sleep(interval)

# Function to calculate the flash interval based on sensor reading
def calculate_flash_interval(reading):
    # Calculate the interval based on reading
    interval = MAX_INTERVAL - (reading / 1023.0) * (MAX_INTERVAL - MIN_INTERVAL)
    return max(MIN_INTERVAL, min(interval, MAX_INTERVAL))


def parseLogPacket(message):  
    incomingSwarmID = setAndReturnSwarmID((message[2]))
    logString = ""
    for i in range(0, message[3]):
        logString = logString + chr(message[i+5])
    swarmID = message[2] # Master ESP ID
    # Split the logString by commas
    log_parts = logString.split(',')
    # Extract sensorValue (4th element, index 3)
    sensorValue = int(log_parts[3])	
    return logString, swarmID, sensorValue

def setAndReturnSwarmID(incomingID):
    for i in range(0,SWARMSIZE):
        if (swarmStatus[i][5] == incomingID):
            return i
        else:
            if (swarmStatus[i][5] == 0):  # not in the system, so put it in
    
                swarmStatus[i][5] = incomingID
                print("incomingID %d " % incomingID)
                print("assigned #%d" % i)
                return i 
    # if we get here, then we have a new swarm member.   
    # Delete the oldest swarm member and add the new one in 
    # (this will probably be the one that dropped out)  
    oldTime = time.time()
    oldSwarmID = 0
    for i in range(0,SWARMSIZE):
        if (oldTime > swarmStatus[i][1]):
            ldTime = swarmStatus[i][1]
            oldSwarmID = i
    # remove the old one and put this one in....
    swarmStatus[oldSwarmID][5] = incomingID
    # the rest will be filled in by Light Packet Receive
    print("oldSwarmID %i" % oldSwarmID)
 
    return oldSwarmID

def collect_master_reading():
    # Collects readings from Master ESP
    # Also computes cumulative master durations of each ESP device for the current session
    # Also broadcasts server IP periodically so that new ESPs can discover rbpi
    global last_server_broadcast, master_led_pin, flash_interval, current_master_id, last_bucket_start_time
    global cumulative_durations, last_master_timestamp
    while True:
        if not reset_event.is_set():
            # Receive data from the Master ESP8266
            message, addr = s.recvfrom(1024)
            
            if ((message[1]) == LOG_TO_SERVER_PACKET):
                print(f"\nSwarm LOG_TO_SERVER_PACKET Received from {addr}")

                # process the Log Packet
                logString, swarmID, sensorValue = parseLogPacket(message)
                print("logString:\t",logString)
                print(f"Master ESP ID:\t{swarmID},\tReading: {sensorValue}\n")
                # Save to log
                save_data_to_file(f"{datetime.now()}, {swarmID}, {sensorValue}")

                # Add the sensor reading to the most recent bucket
                add_to_bucket(sensorValue)

                # Calculate cumulative durations
                current_time = datetime.now()
                with lock:
                    if last_master_timestamp is not None and current_master_id is not None:
                        # Update the duration for current Master
                            duration = (current_time - last_master_timestamp).total_seconds()
                            cumulative_durations[current_master_id] = (
                                cumulative_durations.get(current_master_id, 0) + duration
                            )
                            print(f"Updated duration for Master {current_master_id}: {cumulative_durations[current_master_id]} seconds")

                    # Update the current Master and timestamp
                    last_master_timestamp = current_time
                
                # Determine which LED to flash based on the Master ESP8266
                new_led_pin = get_esp_color(swarmID)
                
                # Calculate flash interval based on the sensor reading
                new_interval = calculate_flash_interval(sensorValue)
                
                # Update LED to flash and flash interval whenever there is a change
                if swarmID != current_master_id or new_interval != flash_interval:
                    with lock:
                        current_master_id = swarmID
                        master_led_pin = new_led_pin
                        flash_interval = new_interval
                        
            # Broadcast server IP periodically
            if (time.time() - last_server_broadcast >  server_broadcast_interval):
                SendDEFINE_SERVER_LOGGER_PACKET(s)
                last_server_broadcast = time.time()

# Read data from the log file
def read_data_from_log():
    data = []
    if log_filename and os.path.exists(log_filename):
        with open(log_filename, "r") as log_file:
            for line in log_file:
                parts = line.strip().split(" - ")
                if len(parts) != 2:
                    continue
                timestamp, details = parts
                master, reading = details.replace("Master: ", "").replace("Reading: ", "").split(", ")
                data.append({
                    "timestamp": datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S.%f"),
                    "master_ip": master,
                    "raw_data": int(reading)
                })
    return data


def append_masters_and_durations_to_log():
    global cumulative_durations
    """Appends masters and their cumulative durations to the current log file."""
    global log_filename
    if not log_filename or not os.path.exists(log_filename):
        print("No log file to append to.")
        return

    # Append results to the log file
    with open(log_filename, "a") as log_file:
        log_file.write("\n********************** Summary **********************\n")

        # Append all masters
        log_file.write("Devices that became masters:\n")
        for master in cumulative_durations.keys():
            log_file.write(f"{master}\n")

        # Append cumulative durations
        log_file.write("\nMaster Durations:\n")
        for master, duration in cumulative_durations.items():
            log_file.write(f"{master}: {duration:.2f} seconds\n")


def check_button():
    while True:
        # Wait for button to be pressed and released
        button.wait_for_press()
        button.wait_for_release()
        # Reset system after button is pressed and released
        reset_system()


if __name__ == "__main__":
    # Flash the LED for the current Master
    flash_led_thread = Thread(target=flash_master_led, daemon=True)
    flash_led_thread.start()

    # Display data in LED matrix
    display_led_matrix_thread = Thread(target=display_led_matrix, daemon=True)
    display_led_matrix_thread.start()

    # Main loop to receive packets and control LEDs
    # Also computes cumulative master durations of each ESP device for the current session
    # Also broadcasts server IP
    collect_master_reading_thread = Thread(target=collect_master_reading, daemon=True)
    collect_master_reading_thread.start()

    check_button()
