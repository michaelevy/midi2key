'''This code handles MIDI inputs and simulates keyboard or mouse actions.'''
import argparse
import os
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass
from ctypes import c_uint, windll
import mido
import yaml

# Use PortMidi through Pygame unless a backend is explicitly requested.
mido.set_backend(os.environ.get('MIDO_BACKEND', 'mido.backends.pygame'))

KEYEVENTF_UP = 0x0002
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
SENSITIVITY = 30 # Configured via yaml

@dataclass
class Controller:
    '''A MIDI input and its independent note bindings.'''
    port_name: str
    actions: dict


class HeldKeys:
    '''Keep keys held until every source has released them.'''

    def __init__(self):
        self.sources = {}

    def press(self, source, key):
        '''Ignore repeated note-ons from the same source.'''
        if source in self.sources:
            return
        if key not in self.sources.values():
            press_key(key)
        self.sources[source] = key

    def release(self, source):
        '''Release only when no other note is holding this key.'''
        key = self.sources.pop(source, None)
        if key is not None and key not in self.sources.values():
            release_key(key)

    def release_all(self):
        '''Release held keys when listening stops or fails.'''
        for key in set(self.sources.values()):
            release_key(key)
        self.sources.clear()

# Setup argparse
def setup_argparse():
    '''Setup argparse for the program.'''
    version = "2.0"
    parser = argparse.ArgumentParser(
        prog="midi2key.py",
        description="Handle MIDI inputs and simulate keyboard or mouse actions.",
        epilog="https://www.github.com/xEdziu/midi2key")
    parser.add_argument('-l', '--listen-only',
                        action='store_true',
                        help='Only listen to MIDI inputs without simulating any action.')
    parser.add_argument('-p', '--ports',
                        action='store_true',
                        help='Display available MIDI ports')
    parser.add_argument('-v', '--version',
                        action='version',
                        version=f'%(prog)s {version}',
                        help='Show program\'s version number')
    return parser.parse_args()
def handle_ports(args, controllers):
    """List ports or validate all configured controller ports."""
    # Mido exports backend methods dynamically.
    # pylint: disable=no-member
    ports = mido.get_input_names()
    if args.ports:
        if not ports:
            print("No MIDI ports available. Please connect a MIDI device and try again.")
        else:
            print("Accessible MIDI ports:")
            for port in ports:
                print("- ", port)
        return None
    missing = [controller.port_name for controller in controllers
               if controller.port_name not in ports]
    if missing:
        raise ValueError(f"MIDI ports not available: {', '.join(missing)}. "
                         "Use 'python midi2key.py -p' to list available ports.")
    return controllers


def handle_message(message, controller, listen_only, held_keys):
    """Dispatch a note using the mapping belonging to its input port."""
    if message.type not in ('note_on', 'note_off'):
        return
    down = message.type == 'note_on' and message.velocity > 0
    label = 'Key down' if down else 'Key up'
    print(f'[{controller.port_name}] {label}: {message.note}'
          f' (channel {message.channel + 1}, velocity {message.velocity})')
    if listen_only:
        return
    source = (controller.port_name, message.channel, message.note)
    action = controller.actions.get(message.note)
    if not down:
        held_keys.release(source)
    elif callable(action):
        action()
    elif action is not None:
        held_keys.press(source, action)


def handle_messages(inputs, args):
    """Poll every controller without blocking on any one input."""
    held_keys = HeldKeys()
    try:
        while True:
            for controller, inport in inputs:
                for message in inport.iter_pending():
                    handle_message(message, controller, args.listen_only, held_keys)
            time.sleep(0.01)
    finally:
        held_keys.release_all()


def load_config():
    '''Load configuration from config.yaml.'''
    # pylint: disable=global-statement
    global SENSITIVITY
    config_file = 'config.yaml'

    if not os.path.exists(config_file):
        print(f"Error: '{config_file}' not found.")
        print("Please ensure 'config.yaml' is in the same directory.")
        sys.exit(1)

    with open(config_file, 'r', encoding='utf-8') as f:
        config = yaml.safe_load(f)

    if not isinstance(config, dict):
        raise ValueError('config.yaml must contain a YAML mapping.')
    key_map = {str(key).upper(): value for key, value in config.get('keys', {}).items()}
    func_map = {
        'mouse_move_up': mouse_move_up,
        'mouse_move_down': mouse_move_down,
        'mouse_move_left': mouse_move_left,
        'mouse_move_right': mouse_move_right,
        'mouse_left_click': mouse_left_click,
        'mouse_middle_click': mouse_middle_click,
        'mouse_right_click': mouse_right_click,
        'increase_sensitivity': lambda: modify_sensitivity(10),
        'decrease_sensitivity': lambda: modify_sensitivity(-10),
        'reset_sensitivity': reset_sensitivity
    }

    SENSITIVITY = config.get('sensitivity', 30)
    entries = config.get('controllers', [config])
    if not isinstance(entries, list) or not entries:
        raise ValueError('controllers must be a non-empty list.')
    controllers = []
    port_names = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Each controller must contain port_name and bindings.')
        port_name = entry.get('port_name')
        if not isinstance(port_name, str) or not port_name.strip():
            raise ValueError('Each controller needs a non-empty port_name.')
        if port_name in port_names:
            raise ValueError(f"Duplicate controller port_name: '{port_name}'.")
        port_names.add(port_name)
        actions = compile_bindings(entry.get('bindings', {}), key_map, func_map, port_name)
        controllers.append(Controller(port_name, actions))
    return controllers


def compile_bindings(bindings, key_map, func_map, port_name):
    """Resolve one controller's bindings without sharing its note map."""
    if not isinstance(bindings, dict):
        raise ValueError(f"bindings for '{port_name}' must be a YAML mapping.")
    actions = {}
    for note, action_name in bindings.items():
        if isinstance(note, bool) or not isinstance(note, int) or not 0 <= note <= 127:
            raise ValueError(f"Invalid MIDI note '{note}' for '{port_name}'; use 0-127.")
        if action_name is None:
            continue
        if not isinstance(action_name, (int, str)):
            raise ValueError(f"Invalid action for note {note} on '{port_name}'.")
        if action_name in func_map:
            actions[note] = func_map[action_name]
        elif str(action_name).upper() in key_map:
            actions[note] = key_map[str(action_name).upper()]
        else:
            print(f"Warning: Unknown action '{action_name}' for note {note} "
                  f"on '{port_name}'")
    return actions


def main():
    """Open every configured controller and listen until interrupted."""
    args = setup_argparse()
    try:
        if args.ports:
            handle_ports(args, [])
            return
        controllers = handle_ports(args, load_config())
        with ExitStack() as stack:
            inputs = []
            for controller in controllers:
                try:
                    # Some MIDI backends raise a plain Exception for driver errors.
                    # pylint: disable=no-member
                    inport = mido.open_input(controller.port_name)
                except Exception as error:
                    raise OSError(
                        f"Could not open MIDI port '{controller.port_name}': {error}. "
                        "Close other copies of midi2key and any music apps using this "
                        "input (for example Ableton Live or Maschine), then try again. "
                        "If it still fails, reconnect the controller."
                    ) from error
                inport = stack.enter_context(inport)
                inputs.append((controller, inport))
                print(f"Listening on port: {controller.port_name}")
            handle_messages(inputs, args)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f'\nError: {error}')
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nProgram terminated by user.")


def press_key(hex_code):
    '''Press a key based on the hex code provided.'''
    windll.user32.keybd_event(hex_code, 0, 0, 0)
    print(f"Pressed key: {chr(hex_code)}")
def release_key(hex_code):
    '''Release a key based on the hex code provided.'''
    windll.user32.keybd_event(hex_code, 0, KEYEVENTF_UP, 0)
    print(f"Pressed key: {chr(hex_code)}")
def mouse_move_right():
    '''Move the mouse right.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_MOVE), #hex for event that we will be simulating
        c_uint(SENSITIVITY), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse move right")
def mouse_move_left():
    '''Move the mouse left.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_MOVE), #hex for event that we will be simulating
        c_uint(-SENSITIVITY), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse move left")
def mouse_move_up():
    '''Move the mouse up.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_MOVE), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(-SENSITIVITY), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse move up")
def mouse_move_down():
    '''Move the mouse down.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_MOVE), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(SENSITIVITY), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse move down")
def mouse_left_click():
    '''Simulate a left mouse click.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_LEFTDOWN), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_LEFTUP), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse left click")
def mouse_right_click():
    '''Simulate a right mouse click.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_RIGHTDOWN), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_RIGHTUP), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse right click")
def mouse_middle_click():
    '''Simulate a middle mouse click.'''
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_MIDDLEDOWN), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    windll.user32.mouse_event(
        c_uint(MOUSEEVENTF_MIDDLEUP), #hex for event that we will be simulating
        c_uint(0), # dx - horizontal change
        c_uint(0), # dy - vertical change
        c_uint(0), # if mouse wheel used
        c_uint(0)  # additional flags
    )
    print("Mouse middle click")
def modify_sensitivity(value):
    '''Modify the mouse sensitivity.'''
    # pylint: disable=global-statement
    global SENSITIVITY
    SENSITIVITY = max(1, SENSITIVITY + value)
    print(f"New sensitivity: {SENSITIVITY}")
def reset_sensitivity():
    '''Reset the mouse sensitivity to default.'''
    # pylint: disable=global-statement
    global SENSITIVITY
    SENSITIVITY = 30
    print(f"Sensitivity reset: {SENSITIVITY}")
if __name__ == '__main__':
    main()
