"""DeskDora: a desktop agent for Linux, Windows and macOS.

DeskDora operates your desktop for you: you type what you want done and
the agent reads the screen through the operating system's accessibility
tree (AT-SPI), plans the steps with a local model (Ollama), a built-in
deterministic planner, or - only with your own API key - a cloud
provider, and performs the clicking and typing itself -
asking for confirmation before deleting, sending, submitting or installing, and logging every action.
"""

__version__ = "3.9.0"
