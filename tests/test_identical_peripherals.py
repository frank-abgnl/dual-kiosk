from core.peripheral_resolver import PeripheralResolver


def _dev(i, name, port, serial=None, product=(0x1234, 0x5678)):
    return {"id": i, "name": name, "product": product, "serial": serial, "port": port,
            "usb_path": f"/sys/devices/pci0000:00/usb1/1-1/{port}"}


MASTERS = {"seat1": {"pointer": 2, "keyboard": 3}, "seat2": {"pointer": 12, "keyboard": 13}}


def test_identical_devices_assigned_to_bound_usb_port():
    resolver = PeripheralResolver()
    a, b = _dev(10, "Optical USB Mouse", "1-1.1"), _dev(11, "Optical USB Mouse", "1-1.2")
    seats = [
        {"id": "seat1", "is_primary": True, "mouse_name": "Optical USB Mouse", "mouse_port": "1-1.1"},
        {"id": "seat2", "is_primary": False, "mouse_name": "Optical USB Mouse", "mouse_port": "1-1.2"},
    ]
    resolved, assignments, events, spares = resolver.resolve(seats, [a, b], [], MASTERS)
    assert assignments[("seat1", "pointer")]["id"] == 10
    assert assignments[("seat2", "pointer")]["id"] == 11
    assert events == [] and spares == []

    # cables swapped: binding follows the port
    a2 = dict(a, port="1-1.2", usb_path=b["usb_path"])
    b2 = dict(b, port="1-1.1", usb_path=a["usb_path"])
    _, assignments2, _, _ = resolver.resolve(seats, [a2, b2], [], MASTERS)
    assert assignments2[("seat1", "pointer")]["id"] == 11
    assert assignments2[("seat2", "pointer")]["id"] == 10


def test_identical_devices_without_binding_keep_configured_ids():
    resolver = PeripheralResolver()
    a, b = _dev(10, "Optical USB Mouse", "1-1.1"), _dev(11, "Optical USB Mouse", "1-1.2")
    seats = [
        {"id": "seat1", "is_primary": True, "mouse_name": "Optical USB Mouse", "mouse_id": 11},
        {"id": "seat2", "is_primary": False, "mouse_name": "Optical USB Mouse", "mouse_id": 10},
    ]
    _, assignments, _, _ = resolver.resolve(seats, [a, b], [], MASTERS)
    assert assignments[("seat1", "pointer")]["id"] == 11
    assert assignments[("seat2", "pointer")]["id"] == 10


def test_resolver_locked_wins():
    resolver = PeripheralResolver()
    seats = [{"id": "seat1", "is_primary": True, "mouse_name": "Dell Mouse",
              "mouse_ident": {"name": "Dell Mouse", "serial": "SN_DELL", "product": (1, 2)}}]
    dell = {"id": 10, "name": "Dell Mouse", "serial": "SN_DELL", "product": (1, 2)}
    hp = {"id": 11, "name": "HP Mouse", "serial": "SN_HP", "product": (3, 4)}
    _, assignments, _, _ = resolver.resolve(seats, [hp, dell], [], {"seat1": MASTERS["seat1"]})
    assert assignments[("seat1", "pointer")]["id"] == 10


def test_missing_device_is_never_replaced_by_stand_in():
    resolver = PeripheralResolver()
    seats = [{"id": "seat2", "is_primary": False, "mouse_name": "Old Mouse"}]
    other = {"id": 20, "name": "Other Mouse", "product": (5, 6), "serial": "X", "usb_path": "/sys/usb/1-1.3"}
    resolved, assignments, events, _ = resolver.resolve(seats, [other], [], {"seat2": MASTERS["seat2"]})
    assert assignments[("seat2", "pointer")] is None
    assert resolved[0]["mouse_name"] == "Old Mouse"   # config untouched
    assert events == []


def test_same_device_never_on_two_seats():
    resolver = PeripheralResolver()
    solo = {"id": 10, "name": "Solo Mouse", "product": (1, 2), "serial": "SN1"}
    seats = [{"id": "seat1", "is_primary": True, "mouse_name": "Solo Mouse"},
             {"id": "seat2", "is_primary": False, "mouse_name": "Solo Mouse"}]
    resolved, assignments, _, _ = resolver.resolve(seats, [solo], [], MASTERS)
    assert assignments[("seat1", "pointer")]["id"] == 10
    assert assignments[("seat2", "pointer")] is None
    assert resolved[1]["mouse_id"] is None
