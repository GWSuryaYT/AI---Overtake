from pycaw.pycaw import AudioUtilities
import screen_brightness_control as sbc

class Command_Handler:
    def __init__(self):
        print('✅Loaded Comand_handeler')

    def set_volume(self,percentage:int=100, mute:bool=False):

        #initialize
        devices = AudioUtilities.GetSpeakers()
        volume = devices.EndpointVolume

        #set the volume
        devices.volume_percent= percentage

        #mute:
        if mute:
            volume.SetMute(1,None)
            return f'Device is muted. Currnt volume: {percentage}' 
        else:
            volume.SetMute(0,None)
            return f'Removed the mute. Currnt volume: {percentage}'

    def screen_brightness(self,brightness:int=0):
        current_brightness = sbc.get_brightness() # return both screen brightness in a list ex: [10,20] 10 is from screen1.
        sbc.set_brightness(brightness)
        return f'New brightness set to {brightness} from {current_brightness}'

obj = Command_Handler()
print(obj.set_volume(100))
print(obj.screen_brightness(0)) #normally i have it on 0
