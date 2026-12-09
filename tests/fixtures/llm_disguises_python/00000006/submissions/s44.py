def cigarras_tontas():
    caminho = int(input())
    traj = []
    novotraj = []
    while caminho != 0:
        traj += [caminho]
        caminho = int(input())
    for k in range(len(traj) - 1):
        for i in range(k + 1, len(traj)):
            if traj[k] == traj[i]:
                apag(k + 1, i, traj)
    for k in range(len(traj)):
        if traj[k] != None:
            print(traj[k])

def apag(a, b, traj):
    for w in range(a, b + 1):
        traj[w] = None
cigarras_tontas()
