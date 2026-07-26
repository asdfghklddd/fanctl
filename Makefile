CC = clang
CFLAGS = -O2 -framework IOKit

all: smc_fan

smc_fan: smc_fan.c
	$(CC) $(CFLAGS) -o smc_fan smc_fan.c

run: smc_fan
	sudo /usr/bin/python3 fan_server.py

cli: smc_fan
	sudo ./fan_curve.sh balanced

clean:
	rm -f smc_fan

.PHONY: all run cli clean
