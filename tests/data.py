from datetime import time

import gaia_validators as gv


debug_log_file = "gaia.debug.log"

place_name = "home"
place_longitude = 42.0
place_latitude = 7.0


engine_uid = "engine_uid"

ecosystem_uid = "Rfrg5Kiv"
ecosystem_name = "Testing ecosystem"


sensor_uid = "tKstp8EYJx27eQuK"
sensor_info: gv.AnonymousHardwareConfigDict = {
    "name": "VirtualGPIOSensor",
    "active": True,
    "address": "GPIO_19",
    "model": "DHT22",  # The model should automatically be promoted to "virtualDHT22"
    "type": gv.HardwareType.sensor,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
    "measures": ["temperature", "humidity", "absolute_humidity"],
#    "plants": [],
#    "multiplexer_model": None,
}


i2c_sensor_veml7700_uid = "xWQ9uF1bplKs0nk7"
i2c_sensor_veml7700_info: gv.AnonymousHardwareConfigDict = {
    "name": "VirtualI2CSensor_VEML7700",
    "active": True,
    "address": "I2C_default",
    "model": "virtualVEML7700",
    "type": gv.HardwareType.sensor,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
    "measures": ["light"],
#    "plants": [],
#    "multiplexer_model": None,
}


i2c_sensor_ens160_uid = "EUvJqfXvbZ4uZa5J"
i2c_sensor_ens160_info: gv.AnonymousHardwareConfigDict = {
    "name": "VirtualI2CSensor_ENS160",
    "active": True,
    "address": "I2C_0x70#1@default",
    "model": "virtualENS160",
    "type": gv.HardwareType.sensor,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
    "measures": ["TVOC"],
#    "plants": [],
    "multiplexer_model": "TCA9548A",
}


light_uid = "cpgCZFJGGYlIXlLL"
light_info: gv.AnonymousHardwareConfigDict = {
    "name": "VirtualLight",
    "active": True,
    "address": "GPIO_13",
    "model": "virtualgpioDimmable",
    "type": gv.HardwareType.light,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
#    "measures": [],
#    "plants": [],
#    "multiplexer_model": None,
}


heater_uid = "A0oZpCJ50D0ajfJs"
heater_info: gv.AnonymousHardwareConfigDict = {
    "name": "VirtualHeater",
    "active": True,
    "address": "GPIO_12",
    "model": "virtualgpioDimmable",
    "type": gv.HardwareType.heater,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
#    "measures": [],
#    "plants": [],
#    "multiplexer_model": None,
}


humidifier_uid = "QsyOTQEyAgmGDvTk"
humidifier_info: gv.AnonymousHardwareConfigDict = {
    "name": "VirtualHumidifier",
    "active": True,
    "address": "GPIO_20",
    "model": "virtualgpioSwitch",
    "type": gv.HardwareType.humidifier,
    "level": gv.HardwareLevel.environment,
    "groups": ["fogger", "rainer"],
#    "measures": [],
#    "plants": [],
#    "multiplexer_model": None,
}


camera_uid = "aVxKrtCOQHeu8GpN"
camera_info: gv.AnonymousHardwareConfigDict = {
    "name": "Camera",
    "active": True,
    "address": "PICAMERA",
    "model": "PiCamera",
    "type": gv.HardwareType.camera,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
    "measures": ["mpri"],
#    "plants": [],
#    "multiplexer_model": None,
}


inactive_uid = "zos1YEKzdhJTc89j"
inactive_info: gv.AnonymousHardwareConfigDict = {
    "name": "Inactive",
    "active": False,
    "address": "GPIO_21",
    "model": "gpioSwitch",
    "type": gv.HardwareType.actuator,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
#    "measures": [],
#    "plants": [],
#    "multiplexer_model": None,
}


ws_sensor_uid = "P6lkNoGUGeTRm8kI"
ws_sensor_info: gv.AnonymousHardwareConfigDict = {
    "name": "RemoteSensor",
    "active": True,
    "address": "websocket",
    "model": "WebSocketSensor",
    "type": gv.HardwareType.sensor,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
    "measures": ["temperature|°C", "humidity|%"],
#    "plants": [],
#    "multiplexer_model": None,
}


ws_switch_uid = "pkMEVC918eJehEz7"
ws_switch_info: gv.AnonymousHardwareConfigDict = {
    "name": "WSSwitch",
    "active": True,
    "address": "websocket_127.0.0.1",
    "model": "WebSocketSwitch",
    "type": gv.HardwareType.humidifier,
    "level": gv.HardwareLevel.environment,
    "groups": ["fogger"],
#    "measures": [],
#    "plants": [],
#    "multiplexer_model": None,
}


ws_dimmer_uid = "IVkqIEzUWSRDIYOq"
ws_dimmer_info: gv.AnonymousHardwareConfigDict = {
    "name": "WSDimmer",
    "active": True,
    "address": "websocket",
    "model": "WebSocketDimmer",
    "type": gv.HardwareType.dehumidifier,
    "level": gv.HardwareLevel.environment,
#    "groups": None,
#    "measures": [],
#    "plants": [],
#    "multiplexer_model": None,
}


hardware_uid = sensor_uid
hardware_info = sensor_info


IO_dict = {
    sensor_uid: sensor_info,
    i2c_sensor_veml7700_uid: i2c_sensor_veml7700_info,
    i2c_sensor_ens160_uid: i2c_sensor_ens160_info,
    light_uid: light_info,
    heater_uid: heater_info,
    humidifier_uid: humidifier_info,
    camera_uid: camera_info,
    inactive_uid: inactive_info,
    ws_sensor_uid: ws_sensor_info,
    ws_switch_uid: ws_switch_info,
    ws_dimmer_uid: ws_dimmer_info,
}


plant_uid = "bQE9vYe46B0maQ91"
plant_info: gv.AnonymousPlantConfigDict = {
    "name": "plant",
    "species": "plant",
    "sowing_date": None,
    "hardware": [hardware_uid],
}


sun_times = {
    "twilight_begin": time(6, 15),
    "sunrise": time(7, 0),
    "sunset": time(20, 0),
    "twilight_end": time(20, 45),
}

lighting_start = time(8, 00)
lighting_stop = time(20, 00)
lighting_method = gv.LightingMethod.fixed


temperature_cfg: gv.AnonymousClimateConfigDict = {
    "day": 42.0,
    "night": 21.0,
    "hysteresis": 2.0,
    "alarm": None,
    "linked_actuator_group_decrease": gv.DEFAULT,
    "linked_actuator_group_increase": gv.DEFAULT,
    "linked_measure": gv.DEFAULT,
}


humidity_cfg: gv.AnonymousClimateConfigDict = {
    "day": 45.0,
    "night": 40.0,
    "hysteresis": 5.0,
    "alarm": None,
    "linked_actuator_group_decrease": "dehumidifier",
    "linked_actuator_group_increase": "fogger",
    "linked_measure": "absolute_humidity",
}


wind_cfg: gv.AnonymousClimateConfigDict = {
    "day": 75.0,
    "night": 15.0,
    "hysteresis": 2.0,
    "alarm": None,
    "linked_actuator_group_decrease": gv.DEFAULT,
    "linked_actuator_group_increase": gv.DEFAULT,
    "linked_measure": gv.DEFAULT,
}


climate_cfg: dict[str, gv.AnonymousClimateConfigDict] = {
    "temperature": temperature_cfg,
    "humidity": humidity_cfg,
    "wind": wind_cfg,
}


rain_cfg: gv.AnonymousWeatherConfigDict = {
    "pattern": "0 * * * *",
    "duration": 30,
    "level": 100.0,
    "linked_actuator_group": "rainer",
}


weather_cfg: dict[str, gv.AnonymousWeatherConfigDict] = {
    "rain": rain_cfg,
}


def get_ecosystem_info(
        hardware_dict: dict | None = None,
        plants_dict: dict | None = None,
        climate_dict: dict | None = None,
        weather_dict: dict | None = None,
):
    return {
        ecosystem_uid: {
            "name": ecosystem_name,
            "status": False,
            "management": {
                "sensors": False,
                "light": False,
                "climate": False,
                "watering": False,
                "health": False,
                "alarms": False,
                "pictures": False,
                "database": False,
            },
            "environment": {
                "chaos": {
                    "frequency": 0,
                    "duration": 1,
                    "intensity": 0.0,
                },
                "nycthemeral_cycle": {
                    "day": lighting_start,
                    "night": lighting_stop,
                    "lighting": lighting_method,
                },
                "climate": climate_dict or {},
                "weather": weather_dict or {},
            },
            "hardware": hardware_dict or {},
            "plants": plants_dict or {},
        },
    }
